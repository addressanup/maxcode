"""P2 signed-update verification: release manifest gate tests."""

import base64
import hashlib
import json
import sys
import tempfile
import unittest
from pathlib import Path

from harness_state import Conflict
from harness_runtime import release_verify
from harness_runtime.control import Runtime
from harness_runtime.store import RUNTIME_FORMAT, fixture_config

sys.path.insert(0, str(Path(__file__).resolve().parent))
from test_providers import invoke, valid_cli

# A throwaway test-only RSA-2048 pair; never a real release key.
TEST_N = int("C33A4AF28C433FE344A547B47A5F629677A47FDF1B7666F28FFCBA7871D6DEEFD259F0F5E05023EA17"
             "9603EEA7FF0FF70970F4852B0487AC599F2F8570863A4AC6A47BD7453D94CB7107FC2AFE52FDD8D7AE3C"
             "70B605A17501899F61F7A943B56FBB66EF3E267361BF27E1F6D674757DD483530A8500C8880D301B982A"
             "6AA81C346A3AE49A086A25C5112DD8BF134220C65A5420BE424E43A589E8B9CB18ED1625E17AA8DDEBB88"
             "96C885B6682D493DE3FDCA6905AC9E5E3F7053CCDE7BE30D74AA5B6FDF173AFD0F5CEB8D54F9B113645E"
             "9BADD503BBEF677D4180D4C0976AF044731C7E9017FAE1975DF3DF4EFA8E5E6F4C9A79636F6F3DD014A"
             "92D7C5B10F", 16)
TEST_D = int("C204ADB54CD60CA9257088C98110489F36FA01A6CDD926C88B76642F0D1BB8E5680CC09EEAB55A6BEB"
             "D2C7C7A7A7A1CB25D3DEFE75590428B1CCB4E28D88A867E5F053AF05FE046106CD23BBEA92B9FA85A6802"
             "4979112FB8072B03621765376FE3AA53AC06E601ED565A278B87A76C57DACA19B83C0DA89F3694B13379C"
             "55C22B671873F23526A3A49D6CFA3635C32573A59A74BF4A0882EC2137F55872BAAB57E143C9B81B0463A"
             "83A68F6E60F7E56EEEC35DB25B973D6A4C8680594CA01610F8C36DE90DB95279C80684E554BC50C5C8048"
             "8EB1AC47C61D30047FAE99227F5612D2ED6F601CF3AEDEBFDD2D0776B80F1E8881E5BD7E0D1A7615BC490"
             "19D21", 16)
TEST_E = 65537

_PREFIX = bytes.fromhex("3031300d060960864801650304020105000420")


def _sign(message):
    digest = hashlib.sha256(message).digest()
    width = (TEST_N.bit_length() + 7) // 8
    encoded = (b"\x00\x01" + b"\xff" * (width - len(digest) - len(_PREFIX) - 3)
               + b"\x00" + _PREFIX + digest)
    return base64.b64encode(
        pow(int.from_bytes(encoded, "big"), TEST_D, TEST_N).to_bytes(width, "big")).decode()


def _b64u(value):
    return base64.urlsafe_b64encode(
        value.to_bytes((value.bit_length() + 7) // 8, "big")).rstrip(b"=").decode()


TEST_JWK = {"kty": "RSA", "n": _b64u(TEST_N), "e": _b64u(TEST_E)}


@unittest.skipUnless(sys.platform in ("linux", "darwin"), "POSIX diagnostic runtime")
class ReleaseVerifyTests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        Runtime(self.directory.name)
        self.work = tempfile.TemporaryDirectory()
        key = Path(self.work.name) / "release.jwk"
        key.write_text(json.dumps(TEST_JWK))
        key.chmod(0o600)
        package = Path(self.work.name) / "package.tar.gz"
        package.write_bytes(b"fake package bytes")
        self.package = package

    def tearDown(self):
        self.directory.cleanup()
        self.work.cleanup()

    def _manifest(self, **overrides):
        manifest = {"schema": 1, "release": "9.9.9", "platform": release_verify._platform(),
                    "runtime_format": RUNTIME_FORMAT,
                    "package_sha256": hashlib.sha256(self.package.read_bytes()).hexdigest()}
        manifest.update(overrides)
        path = Path(self.work.name) / "release.json"
        path.write_text(json.dumps(manifest, sort_keys=True))
        path.with_name("release.json.sig").write_text(_sign(path.read_bytes()))
        return path

    def verify(self, manifest_path, **kwargs):
        kwargs.setdefault("key_path", str(Path(self.work.name) / "release.jwk"))
        return release_verify.verify_release(self.directory.name, str(manifest_path),
                                             str(self.package), **kwargs)

    def test_signed_release_verifies(self):
        result = self.verify(self._manifest())
        self.assertTrue(result["verified"])
        self.assertEqual(result["release"], "9.9.9")
        self.assertIn("verification only", result["install"])

    def test_bad_signature_platform_and_digest_each_refuse(self):
        good = self._manifest()
        signature = Path(self.work.name) / "release.json.sig"
        signature.write_text(_sign(b"a different manifest"))
        with self.assertRaises(release_verify.ReleaseError):
            self.verify(good)
        with self.assertRaises(release_verify.ReleaseError):
            self.verify(self._manifest(platform="linux-riscv64"))
        with self.assertRaises(release_verify.ReleaseError):
            self.verify(self._manifest(package_sha256="0" * 64))
        with self.assertRaises(release_verify.ReleaseError):
            self.verify(self._manifest(release="0.0.1"))
        with self.assertRaises(release_verify.ReleaseError):
            self.verify(self._manifest(runtime_format=RUNTIME_FORMAT - 1))

    def test_missing_and_malformed_key_fail_honestly(self):
        with self.assertRaises(release_verify.ReleaseKeyMissing):
            release_verify.verify_release(self.directory.name, "x", "y")
        bad = Path(self.work.name) / "bad.jwk"
        bad.write_text("not json")
        bad.chmod(0o600)
        with self.assertRaises(release_verify.ReleaseError):
            self.verify(self._manifest(), key_path=str(bad))
        loose = Path(self.work.name) / "loose.jwk"
        loose.write_text(json.dumps(TEST_JWK))
        loose.chmod(0o644)
        with self.assertRaises(release_verify.ReleaseError):
            self.verify(self._manifest(), key_path=str(loose))

    def test_pinned_state_key_verifies_without_flag(self):
        pinned = Path(self.directory.name) / "release.jwk"
        pinned.write_text(json.dumps(TEST_JWK))
        pinned.chmod(0o600)
        result = release_verify.verify_release(self.directory.name, str(self._manifest()),
                                               str(self.package))
        self.assertTrue(result["verified"])

    def test_active_runs_block_the_update_gate(self):
        self.store = Runtime(self.directory.name).store
        self.store.submit(fixture_config(steps=5), idempotency_key="live")
        with self.assertRaises(Conflict):
            self.verify(self._manifest())

    def test_cli_update_verifies_and_schema_holds(self):
        manifest = self._manifest()
        code, response = invoke([
            "--state-dir", self.directory.name, "update",
            "--manifest", str(manifest), "--package", str(self.package),
            "--key", str(Path(self.work.name) / "release.jwk")])
        valid_cli(response)
        self.assertEqual(code, 0)
        self.assertTrue(response["result"]["update"]["verified"])
        code, response = invoke([
            "--state-dir", self.directory.name, "update",
            "--manifest", str(manifest), "--package", str(self.package)])
        valid_cli(response)
        self.assertEqual(code, 8)
        self.assertEqual(response["error"]["code"], "release_key_missing")


if __name__ == "__main__":
    unittest.main()
