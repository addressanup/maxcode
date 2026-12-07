"""Credential profile and store tests. OS stores are faked; real Keychain and
Secret Service writes are opt-in and remove their throwaway items."""

import contextlib
import io
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import harness_runtime
import jsonschema
from harness_state import InvalidSnapshot, NotFound
from harness_runtime import credentials
from harness_runtime.cli import main
from harness_runtime.credentials import (CredentialError, CredentialUnavailable, FileStore, KeychainStore,
                                         SecretServiceStore, add_key, read_secret, remove, status)
from harness_runtime.sandbox import config_directory, policy_for

KEY = "sk-ant-test-abcdefghij1234567890"
SECRET_TOOL_CALLS = []


def validator():
    schema = json.loads(Path(harness_runtime.__file__).with_name("diagnostic-cli.v1.schema.json").read_text())
    return jsonschema.Draft202012Validator(schema)


def fake_secret_tool(behavior):
    """A simulated secret-tool: behavior maps (action) -> (returncode, stdout)."""

    def run(argv, **options):
        SECRET_TOOL_CALLS.append((list(argv), options.get("input")))
        code, out = behavior.get(argv[1], (1, b""))
        return subprocess.CompletedProcess(argv, code, out)

    return run


class FileStoreTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.store = FileStore(root=self.root)

    def test_put_get_remove_round_trip(self):
        self.store.put("cred-one", {"kind": "api_key", "secret": KEY})
        self.assertEqual(self.store.get("cred-one"), {"kind": "api_key", "secret": KEY})
        self.assertEqual(oct((self.root / "credentials" / "cred-one.json").stat().st_mode & 0o777), "0o600")
        self.store.remove("cred-one")
        self.store.remove("cred-one")
        with self.assertRaises(NotFound):
            self.store.get("cred-one")

    def test_mode_owner_and_corruption_are_refused(self):
        self.store.put("cred-one", {"kind": "api_key", "secret": KEY})
        path = self.root / "credentials" / "cred-one.json"
        os.chmod(path, 0o644)
        with self.assertRaises(CredentialError):
            self.store.get("cred-one")
        os.chmod(path, 0o600)
        path.write_text("not json")
        with self.assertRaises(CredentialError):
            self.store.get("cred-one")
        path.write_text(json.dumps(["a", "list"]))
        with self.assertRaises(CredentialError):
            self.store.get("cred-one")
        path.write_text(json.dumps({"secret": KEY}))
        with self.assertRaises(CredentialError):
            self.store.get("cred-one")


class SecretServiceStoreTests(unittest.TestCase):
    def setUp(self):
        SECRET_TOOL_CALLS.clear()
        self.store = SecretServiceStore()

    def test_secrets_ride_stdin_never_arguments(self):
        run = fake_secret_tool({"store": (0, b"")})
        store = SecretServiceStore(run=run)
        store.put("cred-1", {"kind": "api_key", "secret": KEY})
        argv, sent = SECRET_TOOL_CALLS[0]
        self.assertEqual(argv[:2], ["secret-tool", "store"])
        self.assertIn("cred-1", argv)
        self.assertIn(KEY.encode(), sent)
        self.assertNotIn(KEY, " ".join(argv))

    def test_lookup_clear_and_failures(self):
        store = SecretServiceStore(run=fake_secret_tool(
            {"lookup": (0, json.dumps({"kind": "api_key", "secret": KEY}).encode()),
             "clear": (0, b"")}))
        self.assertEqual(store.get("cred-1")["secret"], KEY)
        store.remove("cred-1")
        for behavior, expected in (
                ({"lookup": (1, b"")}, NotFound),
                ({"lookup": (2, b"")}, CredentialUnavailable),
                ({"lookup": (0, b"not json")}, CredentialError),
                ({"clear": (2, b"")}, CredentialUnavailable)):
            with self.subTest(behavior=behavior), \
                    mock.patch.object(store, "_run", fake_secret_tool(behavior)):
                if "lookup" in behavior:
                    with self.assertRaises(expected):
                        store.get("cred-1")
                else:
                    with self.assertRaises(expected):
                        store.remove("cred-1")

    def test_availability_probes_the_service(self):
        tool_present = mock.patch.object(credentials, "_which", return_value=True)
        with tool_present:
            self.assertTrue(SecretServiceStore().available(run=fake_secret_tool({"lookup": (0, b"")}))[0])
            self.assertTrue(SecretServiceStore().available(run=fake_secret_tool({"lookup": (1, b"")}))[0])
            available, reason = SecretServiceStore().available(run=fake_secret_tool({"lookup": (2, b"")}))
            self.assertEqual((available, reason), (False, "credential_store_unavailable"))
        with mock.patch.object(credentials.os, "access", return_value=False), \
                mock.patch.object(credentials, "_which", return_value=False):
            self.assertEqual(SecretServiceStore().available()[0], False)

    def test_the_real_subprocess_path_carries_the_secret_on_stdin(self):
        """A stub secret-tool on PATH proves put/get work through real subprocess.run."""
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        root = Path(temporary.name)
        saved = root / "saved.txt"
        stub = root / "secret-tool"
        stub.write_text(
            "#!/bin/sh\n"
            "case \"$1\" in\n"
            "  store) cat > '%s' ;;\n"
            "  lookup) cat '%s' ;;\n"
            "  clear) rm -f '%s' ;;\n"
            "esac\n" % (saved, saved, saved))
        stub.chmod(0o755)
        with mock.patch.dict(os.environ, {"PATH": str(root) + os.pathsep + os.environ["PATH"]}):
            store = SecretServiceStore()
            self.assertEqual(store.available(), (True, None))
            store.put("cred-1", {"kind": "api_key", "secret": KEY})
            self.assertEqual(json.loads(saved.read_text())["secret"], KEY)
            self.assertEqual(store.get("cred-1")["secret"], KEY)
            store.remove("cred-1")
            with self.assertRaises(NotFound):
                store.get("cred-1")


class ProfileIndexTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.index = self.root / "credential-profiles.json"

    def test_add_status_remove_lifecycle(self):
        profile = add_key("anthropic", "  " + KEY + "\n", label="main", store="file", root=self.root)
        self.assertTrue(profile["id"].startswith("cred-"))
        self.assertEqual(profile["display"], "…7890")
        self.assertEqual(profile["mode"], "api_key")
        self.assertEqual(oct(self.index.stat().st_mode & 0o777), "0o600")
        report = status(root=self.root)
        self.assertEqual(len(report["profiles"]), 1)
        self.assertTrue(report["profiles"][0]["available"])
        self.assertNotIn(KEY, json.dumps(report))
        removed = remove(profile["id"], root=self.root)
        self.assertEqual(removed["id"], profile["id"])
        self.assertEqual(status(root=self.root)["profiles"], [])
        with self.assertRaises(NotFound):
            remove(profile["id"], root=self.root)

    def test_unreadable_and_corrupt_index_fail_closed(self):
        add_key("openai", KEY, store="file", root=self.root)
        os.chmod(self.index, 0o644)
        with self.assertRaises(CredentialError):
            status(root=self.root)
        os.chmod(self.index, 0o600)
        self.index.write_text("broken")
        with self.assertRaises(CredentialError):
            status(root=self.root)

    def test_key_validation(self):
        for bad in ("", "   ", "has space", "new\nline", "x" * 4097):
            with self.subTest(bad=bad[:12]), self.assertRaises(InvalidSnapshot):
                add_key("openai", bad, store="file", root=self.root)
        with self.assertRaises(InvalidSnapshot):
            add_key("unknown-provider", KEY, store="file", root=self.root)

    def test_read_secret_and_availability_tracking(self):
        profile = add_key("openai", KEY, store="file", root=self.root)
        self.assertEqual(read_secret(profile["id"], root=self.root)["secret"], KEY)
        FileStore(root=self.root).remove(profile["id"])
        self.assertFalse(status(root=self.root)["profiles"][0]["available"])
        with self.assertRaises(CredentialUnavailable):
            read_secret(profile["id"], root=self.root)

    def test_store_choices_refuse_when_unusable(self):
        profile = add_key("openai", KEY, store="file", root=self.root)
        self.assertEqual(profile["store"], "file")
        with self.assertRaises(InvalidSnapshot):
            add_key("openai", KEY, store="gnome-keyring", root=self.root)
        with mock.patch.object(credentials, "_store") as factory:
            factory.return_value = mock.Mock(**{"available.return_value": (False, "credential_tool_unavailable")})
            with self.assertRaises(CredentialUnavailable) as caught:
                add_key("openai", KEY, store="auto", root=self.root)
            self.assertIn("--store file", str(caught.exception))

    def test_failed_index_write_removes_the_stored_secret(self):
        with mock.patch.object(credentials, "_save_index", side_effect=OSError("full")):
            with self.assertRaises(OSError):
                add_key("openai", KEY, store="file", root=self.root)
        self.assertEqual(list((self.root / "credentials").glob("*.json")), [])


class AuthCliTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.directory = Path(temporary.name) / "unopened"
        self.config = Path(temporary.name) / "config"

    def invoke(self, *args, stdin_text=""):
        output = io.StringIO()
        stdin = io.StringIO(stdin_text)
        with contextlib.ExitStack() as stack:
            stack.enter_context(contextlib.redirect_stdout(output))
            stack.enter_context(mock.patch.object(sys, "stdin", stdin))
            stack.enter_context(mock.patch.object(
                credentials, "config_directory", return_value=self.config))
            code = main(["--state-dir", str(self.directory), *args])
        self.assertFalse(self.directory.exists())
        response = json.loads(output.getvalue())
        validator().validate(response)
        return code, response

    def test_status_add_key_and_logout_never_touch_state(self):
        code, response = self.invoke("auth", "status")
        self.assertEqual(code, 0)
        auth = response["result"]["auth"]
        self.assertEqual(auth["operation"], "status")
        self.assertEqual(auth["profiles"], [])
        self.assertTrue(auth["stores"]["file"]["available"])
        code, response = self.invoke("auth", "add-key", "--provider", "openai", "--store", "file",
                                     "--label", "work", stdin_text=KEY + "\n")
        self.assertEqual(code, 0)
        profile = response["result"]["auth"]["profile"]
        self.assertTrue(profile["id"].startswith("cred-"))
        self.assertNotIn(KEY, json.dumps(response))
        code, response = self.invoke("auth", "status")
        self.assertEqual(len(response["result"]["auth"]["profiles"]), 1)
        code, response = self.invoke("auth", "logout", profile["id"])
        self.assertEqual(code, 0)
        self.assertEqual(status(root=self.config)["profiles"], [])
        code, response = self.invoke("auth", "logout", "cred-00000000-0000-4000-8000-000000000000")
        self.assertEqual((code, response["error"]["code"]), (2, "not_found"))

    def test_add_key_validation_and_store_refusal(self):
        for extra in (["--provider", "unknown-provider"], ["--provider", "openai", "--store", "vault"]):
            with self.subTest(extra=extra):
                code, response = self.invoke("auth", "add-key", *extra, stdin_text=KEY)
                self.assertEqual(code, 2)
                self.assertEqual(response["error"]["code"], "invalid_snapshot")
        code, response = self.invoke("auth", "add-key", "--provider", "openai", stdin_text="")
        self.assertEqual(code, 2)
        with mock.patch.object(credentials, "_store") as factory:
            factory.return_value = mock.Mock(**{"available.return_value": (False, "x")})
            code, response = self.invoke("auth", "add-key", "--provider", "openai", stdin_text=KEY)
        self.assertEqual((code, response["error"]["code"]), (8, "credential_unavailable"))

    def test_echo_off_prompt_path(self):
        stdin = mock.Mock()
        stdin.isatty.return_value = True
        with mock.patch.object(sys, "stdin", stdin), \
                mock.patch.object(credentials, "config_directory", return_value=self.config), \
                mock.patch("getpass.getpass", return_value=KEY) as prompt:
            with contextlib.redirect_stdout(io.StringIO()):
                code = main(["--state-dir", str(self.directory), "auth", "add-key",
                             "--provider", "anthropic", "--store", "file"])
        self.assertEqual(code, 0)
        prompt.assert_called_once()
        self.assertEqual(len(status(root=self.config)["profiles"]), 1)

    def test_doctor_reports_credentials(self):
        output = io.StringIO()
        with contextlib.redirect_stdout(output), \
                mock.patch.object(credentials, "config_directory", return_value=self.config):
            code = main(["--state-dir", str(self.directory), "doctor"])
        self.assertEqual(code, 0)
        response = json.loads(output.getvalue())
        validator().validate(response)
        credentials_report = response["result"]["credentials"]
        self.assertEqual(set(credentials_report["stores"]), {"file", "keychain", "secret-service"})
        self.assertTrue(response["result"]["capabilities"]["credential_store"])

    def test_sandbox_policy_hides_the_config_directory(self):
        with tempfile.TemporaryDirectory() as temporary:
            policy = policy_for([], Path(temporary), Path(temporary) / "state")
            hidden = {str(path) for path in policy.hidden}
        self.assertIn(str(Path(os.path.realpath(config_directory()))), hidden)


@unittest.skipUnless(os.environ.get("MAXCODE_KEYCHAIN") == "1" and sys.platform == "darwin",
                     "Real Keychain writes are opt-in")
class KeychainPlatformTests(unittest.TestCase):
    def test_throwaway_item_round_trip_and_cleanup(self):
        store = KeychainStore()
        profile = "cred-platform-test"
        try:
            store.put(profile, {"kind": "api_key", "secret": KEY})
            self.assertEqual(store.get(profile)["secret"], KEY)
        finally:
            store.remove(profile)
        with self.assertRaises(NotFound):
            store.get(profile)


@unittest.skipUnless(os.environ.get("MAXCODE_SECRET_SERVICE") == "1" and sys.platform == "linux",
                     "Real Secret Service writes are opt-in")
class SecretServicePlatformTests(unittest.TestCase):
    def test_throwaway_item_round_trip_and_cleanup(self):
        store = SecretServiceStore()
        available, reason = store.available()
        if not available:
            self.skipTest("no Secret Service here: %s" % reason)
        profile = "cred-platform-test"
        try:
            store.put(profile, {"kind": "api_key", "secret": KEY})
            self.assertEqual(store.get(profile)["secret"], KEY)
        finally:
            store.remove(profile)
        with self.assertRaises(NotFound):
            store.get(profile)


if __name__ == "__main__":
    unittest.main()
