"""`harness init` — project configuration, conflicts and K1 adoption records."""

import json
import stat
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "src"))

from harness_state import Conflict, InvalidSnapshot
from harness_runtime.project_init import init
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
