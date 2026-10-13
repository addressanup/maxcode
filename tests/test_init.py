"""`harness init` — project configuration, conflicts and K1 adoption records."""

import json
import stat
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "src"))

from harness_state import Conflict, InvalidSnapshot
from harness_runtime.project_init import init, load_context_files, load_guidance
from test_providers import invoke, valid_cli


class InitTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="maxcode-init-")
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)

    def config(self):
        return json.loads((self.root / "maxcode.json").read_text())

    def test_init_creates_a_private_config_and_reruns_idempotently(self):
        report = init(str(self.root))
        self.assertEqual(report["state"], "created")
        self.assertTrue(report["written"])
        path = self.root / "maxcode.json"
        self.assertEqual(report["config"], str(path))
        self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o600)
        config = self.config()
        self.assertEqual((config["tool"], config["schema_version"], config["guidance"]),
                         ("maxcode", 1, []))
        again = init(str(self.root))
        self.assertEqual((again["state"], again["written"], again["guidance_total"]),
                         ("existing", False, 0))
        self.assertEqual(self.config()["created_at"], config["created_at"])

    def test_init_never_touches_existing_files(self):
        existing = self.root / "AGENTS.md"
        existing.write_text("# project notes\n")
        marker = self.root / "keep.txt"
        marker.write_text("unchanged")
        init(str(self.root))
        self.assertEqual(existing.read_text(), "# project notes\n")
        self.assertEqual(marker.read_text(), "unchanged")

    def test_foreign_or_malformed_config_conflicts_actionably(self):
        target = self.root / "maxcode.json"
        for content in ("not json", b"\xff\xfe".decode("latin-1"),
                        '{"tool": "other", "schema_version": 1}',
                        '{"tool": "maxcode", "schema_version": 1, "guidance": {}}',
                        "[1, 2]"):
            target.write_text(content)
            with self.assertRaises(Conflict, msg=content[:30]):
                init(str(self.root))
            target.unlink()
        with self.assertRaises(InvalidSnapshot):
            init(str(self.root / "absent"))

    def test_guidance_adoption_binds_digest_and_provenance(self):
        guidance = self.root / "AGENTS.md"
        guidance.write_text("run tests with pytest\n")
        report = init(str(self.root), guidance=["AGENTS.md"])
        self.assertEqual(report["guidance_total"], 1)
        adopted, = report["guidance_adopted"]
        import hashlib
        self.assertEqual(adopted["sha256"],
                         hashlib.sha256(b"run tests with pytest\n").hexdigest())
        record, = self.config()["guidance"]
        self.assertEqual(record["scope"], "project")
        self.assertEqual(record["resolved"], str(guidance.resolve()))
        self.assertTrue(record["adopted_at"].endswith("Z"))
        self.assertTrue(record["adopted_by"])
        # Re-adopting a changed file refreshes the digest — stale
        # provenance never silently persists.
        guidance.write_text("run tests with unittest\n")
        again = init(str(self.root), guidance=["AGENTS.md"])
        self.assertEqual(again["guidance_adopted"][0]["sha256"],
                         hashlib.sha256(b"run tests with unittest\n").hexdigest())
        self.assertEqual(len(self.config()["guidance"]), 1)

    def test_init_preserves_the_config_shape_and_symlinks(self):
        init(str(self.root))
        target = self.root / "maxcode.json"
        config = self.config()
        config["future_field"] = {"keep": True}
        target.write_text(json.dumps(config))
        real = self.root / "real.json"
        target.rename(real)
        target.symlink_to(real.name)
        guidance = self.root / "AGENTS.md"
        guidance.write_text("notes\n")
        init(str(self.root), guidance=["AGENTS.md"])
        self.assertTrue(target.is_symlink())
        written = json.loads(real.read_text())
        self.assertEqual(written["future_field"], {"keep": True})
        self.assertEqual(len(written["guidance"]), 1)
        # A malformed guidance record is an actionable conflict, not a crash.
        written["guidance"] = [{"sha256": "x"}]
        real.write_text(json.dumps(written))
        with self.assertRaises(Conflict):
            init(str(self.root), guidance=["AGENTS.md"])

    def test_guidance_refusals(self):
        for missing in ("absent.md", str(self.root)):
            with self.assertRaises(InvalidSnapshot, msg=missing):
                init(str(self.root), guidance=[missing])
        big = self.root / "big.md"
        big.write_bytes(b"x" * (1024 * 1024 + 1))
        with self.assertRaises(InvalidSnapshot):
            init(str(self.root), guidance=[str(big)])
        # A refused adoption leaves no config behind.
        self.assertFalse((self.root / "maxcode.json").exists())

    def test_load_guidance_verifies_digests_at_consumption(self):
        self.assertEqual(load_guidance(str(self.root)), [])
        guidance = self.root / "AGENTS.md"
        guidance.write_text("use pytest\n")
        init(str(self.root), guidance=["AGENTS.md"])
        items = load_guidance(str(self.root))
        self.assertEqual(len(items), 1)
        self.assertEqual(items[0]["text"], "use pytest\n")
        self.assertEqual(items[0]["scope"], "project")
        # AT-15: a changed or vanished file invalidates its adoption —
        # loading refuses rather than trusting stale content.
        guidance.write_text("edited\n")
        with self.assertRaises(Conflict):
            load_guidance(str(self.root))
        init(str(self.root), guidance=["AGENTS.md"])
        self.assertEqual(load_guidance(str(self.root))[0]["text"], "edited\n")
        guidance.unlink()
        with self.assertRaises(Conflict):
            load_guidance(str(self.root))

    def test_agent_config_binds_project_guidance(self):
        from types import SimpleNamespace
        from harness_runtime.cli import _agent_config
        guidance = self.root / "AGENTS.md"
        guidance.write_text("keep diffs small\n")
        init(str(self.root), guidance=["AGENTS.md"])
        args = SimpleNamespace(
            model="gpt-6.1-sol",
            credential="cred-" + "0" * 8 + "-0000-0000-0000-000000000000",
            task="t", task_file=None, instructions=None, tools=None,
            policy=None, contract=None, steps=10, interval_ms=100,
            lifetime_seconds=30, max_steps=16, output_limit=4096,
            repository=str(self.root), context=[])
        config = _agent_config(args)
        self.assertEqual(config["guidance"][0]["text"], "keep diffs small\n")
        self.assertEqual(config["guidance"][0]["path"], "AGENTS.md")
        # Stale adoption fails closed before any task is submitted.
        guidance.write_text("changed\n")
        with self.assertRaises(Conflict):
            _agent_config(args)

    def test_context_files_load_with_digest_provenance(self):
        notes = self.root / "notes.txt"
        notes.write_text("alpha beta\n")
        subdir = self.root / "src"
        subdir.mkdir()
        module = subdir / "m.py"
        module.write_text("x = 1\n")
        items = load_context_files(["notes.txt", "src/m.py"], str(self.root))
        self.assertEqual([i["path"] for i in items], ["notes.txt", "src/m.py"])
        import hashlib
        self.assertEqual(items[0]["sha256"],
                         hashlib.sha256(b"alpha beta\n").hexdigest())
        self.assertEqual(items[1]["resolved"], str(module.resolve()))
        # A repeated or aliased selection dedupes; missing, directory and
        # oversized paths refuse before submit.
        self.assertEqual(len(load_context_files(
            ["notes.txt", "./notes.txt", str(notes)], str(self.root))), 1)
        for bad in ("absent.txt", "src"):
            with self.assertRaises(InvalidSnapshot, msg=bad):
                load_context_files([bad], str(self.root))
        big = self.root / "big.bin"
        big.write_bytes(b"x" * (1024 * 1024 + 1))
        with self.assertRaises(InvalidSnapshot):
            load_context_files([str(big)], str(self.root))

    def test_agent_config_binds_selected_files(self):
        from types import SimpleNamespace
        from harness_runtime.cli import _agent_config
        notes = self.root / "notes.txt"
        notes.write_text("context body\n")
        args = SimpleNamespace(
            model="gpt-6.1-sol",
            credential="cred-" + "0" * 8 + "-0000-0000-0000-000000000000",
            task="t", task_file=None, instructions=None, tools=None,
            policy=None, contract=None, steps=10, interval_ms=100,
            lifetime_seconds=30, max_steps=16, output_limit=4096,
            repository=str(self.root), context=["notes.txt"])
        config = _agent_config(args)
        self.assertEqual(config["context"][0]["text"], "context body\n")
        notes.write_text("moved\n")
        # Selection is submit-time: the new bytes, honestly digested.
        config = _agent_config(args)
        self.assertEqual(config["context"][0]["text"], "moved\n")

    def test_cli_init_contract(self):
        code, response = invoke(["init", str(self.root)])
        self.assertEqual(code, 0)
        valid_cli(response)
        self.assertEqual(response["result"]["init"]["state"], "created")
        code, response = invoke(
            ["init", str(self.root), "--guidance", "missing.md"])
        self.assertEqual(code, 2)
        (self.root / "maxcode.json").write_text("corrupt")
        code, response = invoke(["init", str(self.root)])
        self.assertEqual(code, 11)


if __name__ == "__main__":
    unittest.main()
