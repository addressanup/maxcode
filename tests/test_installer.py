"""End-to-end tests for the one-line `install.sh` installer and uninstaller."""

import importlib.util
import os
import site
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
INSTALLER = ROOT / "install.sh"


def _load_release_builder():
    path = ROOT / "packaging" / "homebrew" / "build_release.py"
    spec = importlib.util.spec_from_file_location("build_release_for_installer", str(path))
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class InstallerScriptTests(unittest.TestCase):
    def test_posix_shell_syntax_and_piped_help(self):
        syntax = subprocess.run(
            ["/bin/sh", "-n", str(INSTALLER)],
            capture_output=True, text=True, check=False,
        )
        self.assertEqual(syntax.returncode, 0, syntax.stderr)

        # Simulate `curl ... | sh -s -- --help` where $0 is `sh`.
        piped = subprocess.run(
            ["/bin/sh", "-s", "--", "--help"],
            input=INSTALLER.read_text(encoding="utf-8"),
            capture_output=True, text=True, check=False,
        )
        self.assertEqual(piped.returncode, 0, piped.stderr)
        self.assertIn("curl -fsSL", piped.stdout)
        self.assertIn("--uninstall", piped.stdout)

    def test_offline_tarball_install_upgrade_and_uninstall_preserve_state(self):
        builder = _load_release_builder()
        with tempfile.TemporaryDirectory(prefix="maxcode-inst-test-") as temporary:
            tmp = Path(temporary)
            built = builder.build_homebrew_release(tmp / "dist", version="0.1.0")
            tarball = Path(built["package_path"])
            home_dir = tmp / "home"
            install_dir = tmp / "app"
            bin_dir = tmp / "bin"
            state_dir = tmp / "state"
            home_dir.mkdir()
            state_dir.mkdir()
            (state_dir / "sentinel.txt").write_text("keep-me", encoding="utf-8")

            env = dict(os.environ)
            env.pop("XDG_STATE_HOME", None)
            # Supply only the test venv's third-party site-packages (not `src/`)
            # so this offline test proves maxcode itself loads from install_dir.
            env["PYTHONPATH"] = os.pathsep.join(site.getsitepackages())
            env.update({
                "HOME": str(home_dir),
                "MAXCODE_HOME": str(install_dir),
                "MAXCODE_BIN_DIR": str(bin_dir),
                "MAXCODE_PYTHON": sys.executable,
            })

            # First install from release tarball (offline using current venv's site-packages).
            res = subprocess.run(
                [
                    "/bin/sh", str(INSTALLER),
                    "--from", str(tarball),
                    "--use-system-site-packages",
                    "--no-doctor",
                ],
                env=env, capture_output=True, text=True, timeout=60, check=False,
            )
            self.assertEqual(res.returncode, 0, res.stdout + res.stderr)
            self.assertTrue((bin_dir / "maxcode").is_symlink())
            self.assertTrue((bin_dir / "harness").is_symlink())

            # Installed `maxcode` and `harness` binaries run cleanly.
            help_res = subprocess.run(
                [str(bin_dir / "maxcode"), "--help"],
                env=env, capture_output=True, text=True, timeout=20, check=False,
            )
            self.assertEqual(help_res.returncode, 0, help_res.stderr)
            self.assertIn("safe local coding assistant", help_res.stdout)

            tasks_res = subprocess.run(
                [str(bin_dir / "maxcode"), "tasks"],
                env=env, capture_output=True, text=True, timeout=20, check=False,
            )
            self.assertEqual(tasks_res.returncode, 0, tasks_res.stdout + tasks_res.stderr)
            self.assertTrue((home_dir / ".local" / "state" / "maxcode" / "state.sqlite3").is_file())

            harness_res = subprocess.run(
                [str(bin_dir / "harness"), "--help"],
                env=env, capture_output=True, text=True, timeout=20, check=False,
            )
            self.assertEqual(harness_res.returncode, 0, harness_res.stderr)

            # Re-running install cleanly replaces the venv (idempotent upgrade).
            upgrade = subprocess.run(
                [
                    "/bin/sh", str(INSTALLER),
                    "--from", str(tarball),
                    "--use-system-site-packages",
                    "--no-doctor",
                ],
                env=env, capture_output=True, text=True, timeout=60, check=False,
            )
            self.assertEqual(upgrade.returncode, 0, upgrade.stdout + upgrade.stderr)
            self.assertTrue((bin_dir / "maxcode").is_symlink())
            self.assertFalse((install_dir / "venv.backup").exists())

            # Uninstall removes app and symlinks but never touches saved state.
            uninstall = subprocess.run(
                ["/bin/sh", str(INSTALLER), "--uninstall"],
                env=env, capture_output=True, text=True, timeout=20, check=False,
            )
            self.assertEqual(uninstall.returncode, 0, uninstall.stderr)
            self.assertFalse((bin_dir / "maxcode").exists())
            self.assertFalse((bin_dir / "harness").exists())
            self.assertFalse(install_dir.exists())
            self.assertEqual((state_dir / "sentinel.txt").read_text(encoding="utf-8"), "keep-me")

    def test_maxcode_update_command_uses_local_installer_cleanly(self):
        import io
        from unittest import mock
        from harness_runtime import ux_cli

        calls = []

        def _fake_run(argv, **kwargs):
            calls.append(list(argv))
            return subprocess.CompletedProcess(argv, 0)

        out, err = io.StringIO(), io.StringIO()
        with mock.patch("subprocess.run", side_effect=_fake_run):
            code = ux_cli.main(["update", "--from", str(ROOT)], out=out, err=err)
        self.assertEqual(code, 0, err.getvalue())
        self.assertEqual(len(calls), 1)
        self.assertEqual(calls[0][0], "sh")
        self.assertEqual(Path(calls[0][1]), INSTALLER.resolve())
        self.assertIn("--from", calls[0])
        self.assertIn(str(ROOT), calls[0])


if __name__ == "__main__":
    unittest.main()
