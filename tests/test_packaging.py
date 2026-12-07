"""Part 4 release packaging, signing, and Linux Landlock fallback tests."""

import ctypes
import hashlib
import importlib.util
import io
import json
import os
import shutil
import stat
import subprocess
import sys
import tarfile
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import harness_runtime
import jsonschema
from harness_runtime import landlock_exec, release_sign, release_verify, sandbox
from harness_runtime.control import Runtime
from harness_runtime.store import RUNTIME_FORMAT

ROOT = Path(__file__).resolve().parent.parent


def _load_module(name: str, path: Path):
    spec = importlib.util.spec_from_file_location(name, str(path))
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


build_deb = _load_module("build_deb", ROOT / "packaging" / "debian" / "build_deb.py")
build_release = _load_module("build_release", ROOT / "packaging" / "homebrew" / "build_release.py")


def _parse_ar(data: bytes) -> dict:
    assert data[:8] == b"!<arch>\n", "Invalid ar archive magic"
    pos = 8
    members = {}
    while pos < len(data):
        header = data[pos:pos + 60].decode("ascii")
        name = header[:16].strip()
        size = int(header[48:58].strip())
        pos += 60
        members[name] = data[pos:pos + size]
        pos += size
        if size % 2 == 1:
            pos += 1
    return members


def _cli_validator():
    schema = json.loads(
        Path(harness_runtime.__file__).with_name("diagnostic-cli.v1.schema.json").read_text(
            encoding="utf-8"
        )
    )
    return jsonschema.Draft202012Validator(schema)


class ReleaseSigningTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)

    def test_keygen_sign_and_verify_roundtrip(self):
        pub = self.root / "release.jwk"
        priv = self.root / "release-private.jwk"
        info = release_sign.write_keypair(pub, priv, bits=2048)
        self.assertEqual(info["bits"], 2048)
        self.assertEqual(stat.S_IMODE(pub.stat().st_mode), 0o600)
        self.assertEqual(stat.S_IMODE(priv.stat().st_mode), 0o600)

        pkg = self.root / "maxcode-9.9.9.tar.gz"
        pkg.write_bytes(b"deterministic release package payload")
        manifest_path = self.root / "release.manifest.json"
        signed = release_sign.create_signed_manifest(
            pkg,
            release="9.9.9",
            platform=release_verify._platform(),
            private_key_path=priv,
            manifest_path=manifest_path,
        )
        self.assertTrue(Path(signed["signature_path"]).is_file())

        state_dir = self.root / "state"
        Runtime(state_dir)
        verified = release_verify.verify_release(
            state_dir, str(manifest_path), str(pkg), key_path=str(pub)
        )
        self.assertTrue(verified["verified"])
        self.assertEqual(verified["release"], "9.9.9")

        # Tampering with package bytes must fail verification.
        pkg.write_bytes(b"tampered payload")
        with self.assertRaises(release_verify.ReleaseError):
            release_verify.verify_release(
                state_dir, str(manifest_path), str(pkg), key_path=str(pub)
            )

    def test_private_key_permissions_and_cli_script(self):
        pub = self.root / "cli-pub.jwk"
        priv = self.root / "cli-priv.jwk"
        script = ROOT / "packaging" / "sign_release.py"
        gen = subprocess.run(
            [sys.executable, str(script), "keygen", "--public", str(pub),
             "--private", str(priv), "--bits", "2048"],
            capture_output=True, text=True, check=False,
        )
        self.assertEqual(gen.returncode, 0, gen.stderr)
        pkg = self.root / "pkg.deb"
        pkg.write_bytes(b"deb bytes")
        manifest = self.root / "pkg.manifest.json"
        sign = subprocess.run(
            [sys.executable, str(script), "sign", "--private", str(priv),
             "--package", str(pkg), "--release", "9.9.9",
             "--platform", "linux-arm64", "--manifest", str(manifest)],
            capture_output=True, text=True, check=False,
        )
        self.assertEqual(sign.returncode, 0, sign.stderr)
        self.assertTrue(manifest.is_file())
        self.assertTrue(manifest.with_name("pkg.manifest.json.sig").is_file())

        # World-readable private key must be rejected.
        priv.chmod(0o644)
        with self.assertRaises(release_verify.ReleaseError):
            release_sign.read_private_key(priv)


class DebianPackagingTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)

    def test_builds_reproducible_signed_debs_with_apparmor_profile(self):
        pub = self.root / "release.jwk"
        priv = self.root / "release-private.jwk"
        release_sign.write_keypair(pub, priv, bits=2048)

        out1 = self.root / "out1"
        out2 = self.root / "out2"
        for arch in ("arm64", "amd64"):
            built = build_deb.build_deb(
                arch,
                out1,
                version="9.9.9",
                release_key_path=pub,
                private_key_path=priv,
            )
            rebuilt = build_deb.build_deb(
                arch,
                out2,
                version="9.9.9",
                release_key_path=pub,
                private_key_path=priv,
            )
            # Reproducible build check: identical SHA-256 across builds.
            self.assertEqual(built["package_sha256"], rebuilt["package_sha256"])

            deb_bytes = Path(built["package_path"]).read_bytes()
            members = _parse_ar(deb_bytes)
            self.assertEqual(list(members.keys()), ["debian-binary", "control.tar.gz", "data.tar.gz"])
            self.assertEqual(members["debian-binary"], b"2.0\n")

            with tarfile.open(fileobj=io.BytesIO(members["control.tar.gz"]), mode="r:gz") as ctar:
                control_names = {m.name.lstrip("./") for m in ctar.getmembers() if m.isfile()}
                self.assertEqual(control_names, {"control", "conffiles", "md5sums", "postinst", "prerm"})
                control = ctar.extractfile("./control").read().decode("utf-8")
                self.assertIn("Package: maxcode", control)
                self.assertIn("Architecture: %s" % arch, control)
                self.assertIn("python3 (>= 3.12)", control)
                self.assertIn("bubblewrap", control)
                conffiles = ctar.extractfile("./conffiles").read().decode("utf-8")
                self.assertIn("/etc/apparmor.d/maxcode-bwrap", conffiles)
                md5sums = ctar.extractfile("./md5sums").read().decode("utf-8")

            with tarfile.open(fileobj=io.BytesIO(members["data.tar.gz"]), mode="r:gz") as dtar:
                data_members = {m.name.lstrip("./"): m for m in dtar.getmembers() if m.isfile()}
                self.assertIn("usr/bin/harness", data_members)
                self.assertEqual(data_members["usr/bin/harness"].mode & 0o777, 0o755)
                self.assertIn("usr/bin/maxcode", data_members)
                self.assertEqual(data_members["usr/bin/maxcode"].mode & 0o777, 0o755)
                self.assertIn("etc/apparmor.d/maxcode-bwrap", data_members)
                self.assertIn("usr/share/maxcode/release.jwk", data_members)
                self.assertIn("usr/lib/maxcode/src/harness_runtime/cli.py", data_members)
                self.assertIn("usr/lib/maxcode/src/harness_runtime/diagnostic-cli.v1.schema.json", data_members)
                profile_text = dtar.extractfile(data_members["etc/apparmor.d/maxcode-bwrap"]).read().decode("utf-8")
                self.assertIn("abi <abi/4.0>", profile_text)
                self.assertIn("userns,", profile_text)
                # Verify md5sums entry matches actual archive bytes.
                harness_md5 = hashlib.md5(
                    dtar.extractfile(data_members["usr/bin/harness"]).read()
                ).hexdigest()
                self.assertIn("%s  usr/bin/harness" % harness_md5, md5sums)

            # Verify detached RS256 signature on manifest.
            manifest_bytes = Path(built["manifest_path"]).read_bytes()
            sig_text = Path(built["signature_path"]).read_text(encoding="utf-8").strip()
            import base64
            n, e = release_verify._read_key(pub)
            self.assertTrue(release_verify._rs256_verify(n, e, manifest_bytes, base64.b64decode(sig_text)))
            manifest_doc = json.loads(manifest_bytes)
            self.assertEqual(manifest_doc["runtime_format"], RUNTIME_FORMAT)
            self.assertEqual(manifest_doc["platform"], build_deb.DEBIAN_ARCH_TO_PLATFORM[arch])


class HomebrewPackagingTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)

    def test_builds_reproducible_tarball_valid_formula_and_signed_manifest(self):
        pub = self.root / "release.jwk"
        priv = self.root / "release-private.jwk"
        release_sign.write_keypair(pub, priv, bits=2048)
        wheels = self.root / "wheels"
        wheels.mkdir()
        (wheels / "jsonschema-4.25.1-py3-none-any.whl").write_bytes(b"fake-wheel")

        built = build_release.build_homebrew_release(
            self.root / "dist",
            version="9.9.9",
            release_key_path=pub,
            private_key_path=priv,
            wheelhouse_dir=wheels,
        )
        tarball = Path(built["package_path"])
        formula = Path(built["formula_path"])
        self.assertTrue(tarball.is_file())
        self.assertTrue(formula.is_file())

        formula_text = formula.read_text(encoding="utf-8")
        self.assertIn('depends_on "python@3.12"', formula_text)
        self.assertIn("depends_on :macos", formula_text)
        self.assertIn("depends_on arch: :arm64", formula_text)
        self.assertIn(built["package_sha256"], formula_text)
        self.assertIn("--no-index", formula_text)
        self.assertIn("release.jwk", formula_text)
        self.assertIn('bin.install_symlink libexec/"bin/maxcode"', formula_text)

        if shutil.which("ruby"):
            syntax = subprocess.run(
                ["ruby", "-c", str(formula)],
                capture_output=True, text=True, check=False,
            )
            self.assertEqual(syntax.returncode, 0, syntax.stderr)

        with tarfile.open(tarball, "r:gz") as tar:
            names = {m.name for m in tar.getmembers()}
            self.assertIn("maxcode-9.9.9/pyproject.toml", names)
            self.assertIn("maxcode-9.9.9/constraints.txt", names)
            self.assertIn("maxcode-9.9.9/src/harness_runtime/cli.py", names)
            self.assertIn("maxcode-9.9.9/vendor/wheels/jsonschema-4.25.1-py3-none-any.whl", names)

        if release_verify._platform() == "darwin-arm64":
            state_dir = self.root / "state"
            Runtime(state_dir)
            verified = release_verify.verify_release(
                state_dir, built["manifest_path"], built["package_path"], key_path=str(pub)
            )
            self.assertTrue(verified["verified"])


class LandlockFallbackTests(unittest.TestCase):
    def test_kernel_struct_sizes_match_linux_abi4(self):
        self.assertEqual(ctypes.sizeof(landlock_exec.LandlockRulesetAttr), 16)
        self.assertEqual(ctypes.sizeof(landlock_exec.LandlockPathBeneathAttr), 12)

    def test_rule_plan_hides_state_and_secrets_while_opening_nested_worktree(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(os.path.realpath(temporary))
            state = root / "state"
            ws = state / "workspaces" / "ws-1"
            other_ws = state / "workspaces" / "ws-other"
            secret = root / "secrets"
            run_tmp = root / "run-tmp"
            extra_ro = root / "extra-ro"
            for folder in (ws, other_ws, secret, run_tmp, extra_ro / "ok"):
                folder.mkdir(parents=True)
            (state / "state.sqlite3").write_text("db")
            (secret / "token").write_text("secret")

            plan = landlock_exec.build_rule_plan(
                writable=[str(ws), str(run_tmp)],
                hidden=[str(state), str(secret)],
                network=False,
                uid=1000,
                extra_ro_roots=[str(root)],
            )
            self.assertEqual(plan["handled_net"], landlock_exec.NET_ALL_ABI4)
            self.assertIn(str(ws), plan["rw_paths"])
            self.assertIn(str(run_tmp), plan["rw_paths"])
            # Hidden roots and sibling workspaces must never appear in any allow list.
            all_allowed = set(plan["ro_paths"]) | set(plan["rw_paths"])
            self.assertNotIn(str(root), all_allowed)
            self.assertNotIn(str(state), all_allowed)
            self.assertNotIn(str(other_ws), all_allowed)
            self.assertNotIn(str(secret), all_allowed)
            self.assertIn(str(extra_ro), plan["ro_paths"])

            net_plan = landlock_exec.build_rule_plan(
                writable=[str(ws)], hidden=[str(state)], network=True, uid=1000
            )
            self.assertEqual(net_plan["handled_net"], 0)

    def test_capability_falls_back_to_landlock_and_validates_schema(self):
        def fake_run(argv, **kwargs):
            if argv[0] == sandbox.BWRAP:
                return subprocess.CompletedProcess(argv, 1)
            if "--probe" in argv:
                return subprocess.CompletedProcess(argv, 0)
            return subprocess.CompletedProcess(argv, 1)

        with mock.patch.object(sandbox.sys, "platform", "linux"), \
                mock.patch.object(sandbox.os, "access", return_value=True):
            report = sandbox.capability(run=fake_run)
        self.assertEqual(
            report,
            {"schema_version": 1, "backend": "landlock", "available": True, "reason_code": None},
        )
        # Missing bwrap binary also falls back cleanly when Landlock probe passes.
        with mock.patch.object(sandbox.sys, "platform", "linux"), \
                mock.patch.object(sandbox.os, "access", return_value=False):
            missing_bwrap = sandbox.capability(run=fake_run)
        self.assertEqual(missing_bwrap["backend"], "landlock")
        self.assertTrue(missing_bwrap["available"])

        # Schema accepts landlock in sandboxCheck with honest unsupported git_rewrite.
        check_response = {
            "schema_version": 1,
            "command": "sandbox",
            "operation_id": None,
            "result": {
                "sandbox_check": {
                    "schema_version": 1,
                    "backend": "landlock",
                    "available": True,
                    "reason_code": None,
                    "passed": True,
                    "checks": [
                        {"name": "workspace_write", "expected": "allowed", "observed": "allowed", "passed": True},
                        {"name": "git_rewrite", "expected": "unsupported", "observed": "unsupported", "passed": True},
                    ],
                }
            },
            "error": None,
        }
        _cli_validator().validate(check_response)

    def test_wrap_uses_landlock_helper_and_refuses_disk_limit(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(os.path.realpath(temporary))
            policy = sandbox.SandboxPolicy((root,), (), (root / "hidden",), root)
            report = {"schema_version": 1, "backend": "landlock", "available": True, "reason_code": None}
            argv, env = sandbox.wrap(["/bin/true"], policy, {"PATH": "/bin"}, report=report)
            self.assertEqual(argv[0], sys.executable)
            self.assertEqual(Path(argv[1]).name, "landlock_exec.py")
            self.assertEqual(argv[-2:], ["--", "/bin/true"])
            self.assertIn("TMPDIR", env)

            disk_policy = sandbox.SandboxPolicy((root,), (), (), root, disk_bytes=4 << 20)
            with self.assertRaises(sandbox.SandboxUnavailable):
                sandbox.wrap(["/bin/true"], disk_policy, {}, report=report)


if __name__ == "__main__":
    unittest.main()
