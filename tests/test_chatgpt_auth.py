import hashlib
import base64
import io
import json
import secrets
import sys
import tempfile
import threading
import time
import unittest
import urllib.parse
import urllib.request
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "src"))

import harness_runtime
from harness_runtime import chatgpt_auth, credentials
from harness_runtime.chatgpt_auth import (begin_login, begin_reauth, finish_login,
                                          fresh_access_token, host_id, logout)
from harness_runtime.cli import main
from harness_runtime.credentials import CredentialError, CredentialUnavailable

_RSA_PREFIX = bytes.fromhex("3031300d060960864801650304020105000420")


def _prime(bits):
    def probably_prime(n):
        if n < 4:
            return n in (2, 3)
        d, r = n - 1, 0
        while d % 2 == 0:
            d //= 2
            r += 1
        for _ in range(24):
            a = secrets.randbelow(n - 3) + 2
            x = pow(a, d, n)
            if x in (1, n - 1):
                continue
            for _ in range(r - 1):
                x = x * x % n
                if x == n - 1:
                    break
            else:
                return False
        return True

    while True:
        candidate = secrets.randbits(bits) | (1 << (bits - 1)) | 1
        if probably_prime(candidate):
            return candidate


def _keypair(bits=1024):
    half = bits // 2
    p, q = _prime(half), _prime(half)
    n, e = p * q, 65537
    d = pow(e, -1, (p - 1) * (q - 1))
    return n, e, d


def _b64url(data):
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode("ascii")


def _b64url_decode(text):
    return base64.urlsafe_b64decode(text + "=" * (-len(text) % 4))


def _jwk(n, e):
    def b64(number):
        return _b64url(number.to_bytes((number.bit_length() + 7) // 8, "big"))
    return {"kty": "RSA", "kid": "test-key", "n": b64(n), "e": b64(e)}


def _sign_jwt(claims, n, e, d, kid="test-key"):
    header = {"alg": "RS256", "typ": "JWT", "kid": kid}
    signing = _b64url(json.dumps(header).encode()) + "." + _b64url(json.dumps(claims).encode())
    digest = hashlib.sha256(signing.encode("ascii")).digest()
    width = (n.bit_length() + 7) // 8
    em = b"\x00\x01" + b"\xff" * (width - len(digest) - len(_RSA_PREFIX) - 3) + b"\x00" + _RSA_PREFIX + digest
    signature = pow(int.from_bytes(em, "big"), d, n).to_bytes(width, "big")
    return signing + "." + _b64url(signature)


class FakeAuthServer(BaseHTTPRequestHandler):
    """OpenAI auth endpoints: authorize→redirect, token, discovery, jwks, revoke."""

    calls = []
    rsa = None        # set by test: (n, e, d)
    base = None       # set by test once bound
    challenge = None  # expected code_challenge seen at authorize
    token_overrides = {}
    claim_overrides = {}
    revoke_status = 200

    def do_GET(self):
        params = dict(urllib.parse.parse_qsl(urllib.parse.urlparse(self.path).query))
        path = urllib.parse.urlparse(self.path).path
        FakeAuthServer.calls.append(("GET", path, params))
        if path == "/authorize":
            FakeAuthServer.challenge = params.get("code_challenge")
            redirect = params["redirect_uri"]
            query = {"code": "auth-code-1", "state": params["state"],
                     "scope": chatgpt_auth.SCOPES, "client_id": "oaiapp_issued_1"}
            self.send_response(302)
            self.send_header("Location", redirect + "?" + urllib.parse.urlencode(query))
            self.send_header("Content-Length", "0")
            self.end_headers()
        elif path == "/.well-known/openid-configuration":
            self._json({"issuer": self.base, "jwks_uri": self.base + "/jwks",
                        "revocation_endpoint": self.base + "/revoke"})
        elif path == "/jwks":
            n, e, _ = self.rsa
            self._json({"keys": [_jwk(n, e)]})
        else:
            self.send_response(404)
            self.end_headers()

    def do_POST(self):
        path = urllib.parse.urlparse(self.path).path
        fields = dict(urllib.parse.parse_qsl(
            self.rfile.read(int(self.headers.get("Content-Length", 0))).decode()))
        FakeAuthServer.calls.append(("POST", path, fields))
        if path == "/oauth/token":
            if fields.get("grant_type") == "authorization_code":
                good = _b64url(hashlib.sha256(fields.get("code_verifier", "").encode()).digest())
                if fields.get("code") != "auth-code-1" or good != self.challenge:
                    self._json({"error": "invalid_grant"}, status=400)
                    return
                self._issue(fields["client_id"], "refresh-1")
            elif fields.get("grant_type") == "refresh_token":
                if fields.get("refresh_token") != "refresh-1":
                    self._json({"error": "invalid_grant"}, status=400)
                    return
                self._issue(fields["client_id"], "refresh-2", access="access-2")
            else:
                self._json({"error": "unsupported_grant_type"}, status=400)
        elif path == "/revoke":
            self.send_response(self.revoke_status)
            self.send_header("Content-Length", "0")
            self.end_headers()
        else:
            self.send_response(404)
            self.end_headers()

    nonce_override = None

    def _issue(self, client_id, refresh, access="access-1"):
        n, e, d = self.rsa
        authorize = next((c for c in reversed(FakeAuthServer.calls) if c[1] == "/authorize"), None)
        claims = {"iss": self.base, "aud": client_id, "sub": "user-123",
                  "email": "user@example.com", "exp": int(time.time()) + 3600,
                  "iat": int(time.time()),
                  "nonce": self.nonce_override or (authorize[2]["nonce"] if authorize else "n/a")}
        claims.update(self.claim_overrides)
        token = {"access_token": access, "refresh_token": refresh,
                 "id_token": _sign_jwt(claims, n, e, d), "token_type": "Bearer",
                 "expires_in": 3600, "scope": chatgpt_auth.SCOPES}
        token.update(self.token_overrides)
        self._json(token)

    def _json(self, payload, status=200):
        body = json.dumps(payload).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *args):
        pass


class FakeAuthTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.rsa = _keypair()

    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        FakeAuthServer.calls = []
        FakeAuthServer.rsa = self.rsa
        FakeAuthServer.challenge = None
        FakeAuthServer.token_overrides = {}
        FakeAuthServer.claim_overrides = {}
        FakeAuthServer.revoke_status = 200
        FakeAuthServer.nonce_override = None
        self.server = HTTPServer(("127.0.0.1", 0), FakeAuthServer)
        self.base = "http://127.0.0.1:%d" % self.server.server_port
        FakeAuthServer.base = self.base
        thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        thread.start()
        self.addCleanup(self.server.server_close)
        self.addCleanup(self.server.shutdown)

    def begin(self, **kwargs):
        return begin_login(root=self.root, store="file", authorize_url=self.base + "/authorize",
                           token_url=self.base + "/oauth/token",
                           discovery_url=self.base + "/.well-known/openid-configuration", **kwargs)

    def drive_browser(self, attempt):
        """Follow the authorize URL like a browser: authorize → 302 → callback."""
        urllib.request.urlopen(attempt["url"], timeout=10).read()

    def login(self, attempt=None, **kwargs):
        attempt = attempt or self.begin(**kwargs)
        thread = threading.Thread(target=self.drive_browser, args=(attempt,))
        thread.start()
        profile = finish_login(attempt, root=self.root)
        thread.join(10)
        return profile

    def plant(self, expires_in=-10, earliest=None):
        from harness_runtime.credentials import add_chatgpt_profile
        item = {"kind": "chatgpt_plan", "access_token": "access-old",
                "refresh_token": "refresh-1", "id_token": "id-1",
                "token_type": "Bearer", "expires_at": time.time() + expires_in,
                "earliest_refresh_at": earliest, "scopes": chatgpt_auth.SCOPES.split(),
                "subject": "user-123", "issuer": self.base, "saved_at": time.time()}
        return add_chatgpt_profile(label=None, display="user@example.com",
                                   client_id="oaiapp_issued_1", item=item,
                                   store="file", root=self.root)


class LoginTests(FakeAuthTest):
    def test_id_token_accepts_audience_array_for_this_client(self):
        for claims in ({"aud": ["oaiapp_issued_1"]},
                       {"aud": ["another-resource", "oaiapp_issued_1"],
                        "azp": "oaiapp_issued_1"}):
            with self.subTest(claims=claims):
                FakeAuthServer.claim_overrides = claims
                self.assertEqual(self.login()["client_id"], "oaiapp_issued_1")

    def test_id_token_refuses_wrong_or_malformed_audiences(self):
        for claims in ({"aud": "another-client"}, {"aud": ["another-client"]},
                       {"aud": []}, {"aud": None},
                       {"aud": ["oaiapp_issued_1", 123]},
                       {"aud": ["oaiapp_issued_1", "another-resource"]},
                       {"aud": "oaiapp_issued_1", "azp": "another-client"}):
            with self.subTest(claims=claims):
                FakeAuthServer.claim_overrides = claims
                with self.assertRaises(CredentialError):
                    self.login()
                self.assertEqual(credentials.status(root=self.root)["profiles"], [])

    def test_full_login_stores_a_plan_profile(self):
        profile = self.login()
        self.assertEqual(profile["mode"], "chatgpt_plan")
        self.assertEqual(profile["client_id"], "oaiapp_issued_1")
        self.assertEqual(profile["display"], "user@example.com")
        item = json.loads((self.root / "credentials" / (profile["id"] + ".json")).read_text())
        self.assertEqual(item["kind"], "chatgpt_plan")
        self.assertEqual(item["refresh_token"], "refresh-1")
        self.assertEqual(item["subject"], "user-123")
        # the nonce exchanged must be the one saved for the attempt
        authorize = next(c for c in FakeAuthServer.calls if c[1] == "/authorize")[2]
        self.assertEqual(authorize["client_id"], "dynamic_agent_client")
        self.assertEqual(authorize["agent_name_hint"], "maxcode")
        self.assertEqual(authorize["ext_agent_host_id"], host_id(self.root))
        self.assertNotIn("access_token", json.dumps(profile))

    def test_state_mismatch_refuses(self):
        attempt = self.begin()
        url = attempt["url"].replace("state=" + attempt["state"][:12], "state=forged-state")
        thread = threading.Thread(target=lambda: urllib.request.urlopen(url, timeout=15).read())
        thread.start()
        with self.assertRaises(CredentialError):
            finish_login(attempt, root=self.root)
        thread.join(20)

    def test_missing_plan_scope_refuses(self):
        FakeAuthServer.token_overrides = {"scope": "openid profile email"}
        with self.assertRaises(CredentialError) as caught:
            self.login()
        self.assertIn("plan", str(caught.exception))

    def test_bad_signature_and_nonce_refuse(self):
        other = _keypair()
        FakeAuthServer.token_overrides = {}
        attempt = self.begin()
        # sign the ID token with the WRONG key
        n2, e2, d2 = other
        original = FakeAuthServer._issue

        def wrong_key(handler, client_id, refresh, access="a"):
            authorize = next((c for c in FakeAuthServer.calls if c[1] == "/authorize"), None)
            claims = {"iss": self.base, "aud": client_id, "sub": "s", "email": "e",
                      "exp": int(time.time()) + 3600,
                      "nonce": authorize[2]["nonce"] if authorize else "n/a"}
            token = {"access_token": "a", "refresh_token": refresh,
                     "id_token": _sign_jwt(claims, n2, e2, d2), "token_type": "Bearer",
                     "expires_in": 3600, "scope": chatgpt_auth.SCOPES}
            handler._json(token)
        FakeAuthServer._issue = wrong_key
        try:
            thread = threading.Thread(target=self.drive_browser, args=(attempt,))
            thread.start()
            with self.assertRaises(CredentialError):
                finish_login(attempt, root=self.root)
            thread.join(10)
        finally:
            FakeAuthServer._issue = original

    def test_nonce_mismatch_refuses(self):
        FakeAuthServer.nonce_override = "forged-nonce"
        with self.assertRaises(CredentialError):
            self.login()

    def test_host_id_is_persistent(self):
        self.assertEqual(host_id(self.root), host_id(self.root))
        self.assertTrue(host_id(self.root).startswith("urn:uuid:"))


class RefreshTests(FakeAuthTest):
    def test_refresh_rotates_the_token_set_once(self):
        profile = self.plant()
        token = fresh_access_token(profile["id"], root=self.root,
                                   token_url=self.base + "/oauth/token")
        self.assertEqual(token, "access-2")
        item = json.loads((self.root / "credentials" / (profile["id"] + ".json")).read_text())
        self.assertEqual(item["refresh_token"], "refresh-2")
        refresh_calls = [c for c in FakeAuthServer.calls if c[0] == "POST"]
        self.assertEqual(len(refresh_calls), 1)

    def test_fresh_token_skips_refresh(self):
        profile = self.plant(expires_in=3600)
        token = fresh_access_token(profile["id"], root=self.root,
                                   token_url=self.base + "/oauth/token")
        self.assertEqual(token, "access-old")
        self.assertFalse([c for c in FakeAuthServer.calls if c[0] == "POST"])

    def test_concurrent_refreshers_share_one_call(self):
        profile = self.plant()
        results = []

        def worker():
            results.append(fresh_access_token(profile["id"], root=self.root,
                                              token_url=self.base + "/oauth/token"))
        threads = [threading.Thread(target=worker) for _ in range(4)]
        for t in threads:
            t.start()
        for t in threads:
            t.join(10)
        self.assertEqual(results, ["access-2"] * 4)
        self.assertEqual(len([c for c in FakeAuthServer.calls if c[0] == "POST"]), 1)

    def test_earliest_refresh_is_respected(self):
        profile = self.plant(earliest=time.time() + 3600)
        with self.assertRaises(CredentialUnavailable):
            fresh_access_token(profile["id"], root=self.root,
                               token_url=self.base + "/oauth/token")

    def test_rejected_refresh_marks_needs_sign_in(self):
        profile = self.plant()
        item_path = self.root / "credentials" / (profile["id"] + ".json")
        item = json.loads(item_path.read_text())
        item["refresh_token"] = "stale"
        item_path.write_text(json.dumps(item))
        with self.assertRaises(CredentialUnavailable):
            fresh_access_token(profile["id"], root=self.root,
                               token_url=self.base + "/oauth/token")
        updated = credentials.describe(profile["id"], root=self.root)
        self.assertTrue(updated["needs_sign_in"])


class ReauthTests(FakeAuthTest):
    def test_reauth_replaces_the_item_and_clears_sign_in(self):
        profile = self.plant()
        document = credentials._load_index(self.root)
        document["profiles"][profile["id"]]["needs_sign_in"] = True
        credentials._save_index(document, self.root)
        attempt = begin_reauth(profile["id"], root=self.root,
                               authorize_url=self.base + "/authorize",
                               token_url=self.base + "/oauth/token",
                               discovery_url=self.base + "/.well-known/openid-configuration")
        params = dict(urllib.parse.parse_qsl(urllib.parse.urlparse(attempt["url"]).query))
        self.assertEqual(params["client_id"], "oaiapp_issued_1")
        self.assertIn("id_token_hint", params)
        self.assertNotIn("agent_name_hint", params)
        updated = self.login(attempt)
        self.assertEqual(updated["id"], profile["id"])
        self.assertFalse(updated.get("needs_sign_in", False))
        item = json.loads((self.root / "credentials" / (profile["id"] + ".json")).read_text())
        self.assertEqual(item["access_token"], "access-1")

    def test_reauth_rejects_a_different_issued_client(self):
        profile = self.plant()
        document = credentials._load_index(self.root)
        document["profiles"][profile["id"]]["client_id"] = "oaiapp_other"
        credentials._save_index(document, self.root)
        attempt = begin_reauth(profile["id"], root=self.root,
                               authorize_url=self.base + "/authorize",
                               token_url=self.base + "/oauth/token",
                               discovery_url=self.base + "/.well-known/openid-configuration")
        thread = threading.Thread(target=self.drive_browser, args=(attempt,))
        thread.start()
        with self.assertRaises(CredentialError):
            finish_login(attempt, root=self.root)
        thread.join(10)


class LogoutTests(FakeAuthTest):
    def test_logout_revokes_then_removes(self):
        profile = self.plant()
        outcome = logout(profile["id"], root=self.root,
                         discovery_url=self.base + "/.well-known/openid-configuration")
        self.assertEqual(outcome["revocation"], "confirmed")
        revoke_calls = [c for c in FakeAuthServer.calls if c[1] == "/revoke"]
        self.assertEqual(revoke_calls[0][2]["token"], "refresh-1")
        self.assertNotIn(profile["id"], credentials._load_index(self.root)["profiles"])

    def test_unconfirmed_revocation_still_removes(self):
        FakeAuthServer.revoke_status = 500
        profile = self.plant()
        outcome = logout(profile["id"], root=self.root,
                         discovery_url=self.base + "/.well-known/openid-configuration",
                         sleep=lambda s: None)
        self.assertEqual(outcome["revocation"], "unconfirmed")
        self.assertNotIn(profile["id"], credentials._load_index(self.root)["profiles"])

    def test_unreachable_service_still_removes(self):
        profile = self.plant()
        outcome = logout(profile["id"], root=self.root,
                         discovery_url="http://127.0.0.1:1/.well-known/openid-configuration",
                         sleep=lambda s: None)
        self.assertEqual(outcome["revocation"], "unconfirmed")
        self.assertNotIn(profile["id"], credentials._load_index(self.root)["profiles"])


class CliLoginTests(FakeAuthTest):
    def invoke(self, argv):
        out = io.StringIO()
        err = io.StringIO()
        with mock.patch.object(sys, "stdout", out), \
                mock.patch.object(sys, "stderr", err):
            code = main(argv)
        return code, json.loads(out.getvalue()), err.getvalue()

    def patched_endpoints(self):
        return (mock.patch.object(chatgpt_auth, "AUTHORIZE_URL", self.base + "/authorize"),
                mock.patch.object(chatgpt_auth, "TOKEN_URL", self.base + "/oauth/token"),
                mock.patch.object(chatgpt_auth, "DISCOVERY_URL",
                                  self.base + "/.well-known/openid-configuration"),
                mock.patch.object(chatgpt_auth, "config_directory", return_value=self.root),
                mock.patch.object(credentials, "config_directory", return_value=self.root))

    def test_cli_login_is_schema_valid_and_secret_free(self):
        def browser(url):
            threading.Thread(target=lambda: urllib.request.urlopen(url, timeout=10).read(),
                             daemon=True).start()
            return True
        patchers = self.patched_endpoints()
        try:
            for patcher in patchers:
                patcher.start()
            with mock.patch("webbrowser.open", browser):
                code, response, err = self.invoke(["auth", "login", "chatgpt", "--store", "file"])
        finally:
            for patcher in patchers:
                patcher.stop()
        self.assertEqual(code, 0, err)
        profile = response["result"]["auth"]["profile"]
        self.assertEqual(profile["mode"], "chatgpt_plan")
        self.assertNotIn("access-", out_value := json.dumps(response))
        self.assertNotIn("refresh-", out_value)
        from jsonschema import Draft202012Validator
        schema = json.loads(Path(harness_runtime.__file__).with_name(
            "diagnostic-cli.v1.schema.json").read_text())
        assert Draft202012Validator(schema).is_valid(response), response
        self.assertIn("ChatGPT plan", err)

    def test_cli_logout_reports_revocation(self):
        from harness_runtime.credentials import add_chatgpt_profile
        item = {"kind": "chatgpt_plan", "access_token": "a", "refresh_token": "refresh-1",
                "id_token": "i", "expires_at": 0, "scopes": [], "subject": "s",
                "issuer": self.base, "saved_at": 0}
        profile = add_chatgpt_profile(label=None, display="d", client_id="oaiapp_issued_1",
                                      item=item, store="file", root=self.root)
        patchers = self.patched_endpoints()
        try:
            for patcher in patchers:
                patcher.start()
            code, response, _ = self.invoke(["auth", "logout", profile["id"]])
        finally:
            for patcher in patchers:
                patcher.stop()
        self.assertEqual(code, 0)
        self.assertEqual(response["result"]["auth"]["revocation"], "confirmed")


if __name__ == "__main__":
    unittest.main()
