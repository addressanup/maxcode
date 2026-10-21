"""ChatGPT plan sign-in: dynamic registration, PKCE, refresh and sign-out.

Implements the Sign in with ChatGPT flow documented under
developers.openai.com/siwc and required by
docs/artifacts/changes/credential-storage-design.md. Every endpoint is a
module constant so tests run the whole flow against a local authorization
server. Secrets and tokens never reach logs, arguments or responses.
"""

import base64
import hashlib
import json
import os
import secrets
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

from harness_state import InvalidSnapshot, NotFound
from .credentials import (CredentialError, CredentialUnavailable, describe, _load_index,
                          _now, _private_directory, _save_index, _store)
from .sandbox import config_directory

AUTHORITY = "https://auth.openai.com"
AUTHORIZE_URL = AUTHORITY + "/api/accounts/authorize"
TOKEN_URL = AUTHORITY + "/api/accounts/oauth/token"
DISCOVERY_URL = AUTHORITY + "/.well-known/openid-configuration"
RESOURCE = "https://api.openai.com/v1"
AGENT_NAME = "maxcode"
SCOPES = "openid profile email offline_access resource.invoke chatgpt.tokens.use.direct"
PLAN_SCOPE = "chatgpt.tokens.use.direct"
CALLBACK_PATH = "/auth/callback"
CALLBACK_TIMEOUT_SECONDS = 300
REFRESH_SKEW_SECONDS = 120
REVOKE_RETRIES = 3
REVOKE_BACKOFF_SECONDS = 1.0

HOST_ID_NAME = "chatgpt-host-id"
MANAGE_USAGE_URL = "https://chatgpt.com/settings/usage"


def _b64url(data):
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode("ascii")


def _b64url_decode(text):
    padding = "=" * (-len(text) % 4)
    return base64.urlsafe_b64decode(text + padding)


def host_id(root=None):
    """This machine's persistent opaque host identifier (urn:uuid)."""
    path = (Path(root) if root else config_directory()) / HOST_ID_NAME
    if path.exists():
        value = path.read_text(encoding="utf-8").strip()
        if value:
            return value
    value = "urn:uuid:" + str(uuid.uuid4())
    _private_directory(path.parent)
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as stream:
        stream.write(value + "\n")
    return value


# --- RS256 verification (pure Python: RSASSA-PKCS1-v1_5 with SHA-256) ---------

_RSA_PSS_SHA256_PREFIX = bytes.fromhex("3031300d060960864801650304020105000420")


def _rs256_verify(key, signing_input, signature):
    n = int.from_bytes(_b64url_decode(key["n"]), "big")
    e = int.from_bytes(_b64url_decode(key["e"]), "big")
    if not 0 < len(signature) * 8 <= n.bit_length() + 7:
        raise CredentialError("The ID token signature is malformed")
    decoded = pow(int.from_bytes(signature, "big"), e, n)
    width = (n.bit_length() + 7) // 8
    encoded = decoded.to_bytes(width, "big")
    digest = hashlib.sha256(signing_input).digest()
    expected = b"\x00\x01" + b"\xff" * (width - len(digest) - len(_RSA_PSS_SHA256_PREFIX) - 3) + \
        b"\x00" + _RSA_PSS_SHA256_PREFIX + digest
    if not secrets.compare_digest(encoded, expected):
        raise CredentialError("The ID token signature is invalid")


def _decode_segment(segment, what):
    try:
        return json.loads(_b64url_decode(segment))
    except (ValueError, UnicodeDecodeError) as exc:
        raise CredentialError("The %s is not readable" % what) from exc


def _get_json(url):
    request = urllib.request.Request(url, method="GET")
    try:
        with urllib.request.urlopen(request, timeout=15) as response:
            return json.loads(response.read())
    except (urllib.error.URLError, TimeoutError, OSError, ValueError) as exc:
        raise CredentialUnavailable("The sign-in service did not answer") from exc


def _post_form(url, fields):
    request = urllib.request.Request(
        url, data=urllib.parse.urlencode(fields).encode("utf-8"),
        headers={"content-type": "application/x-www-form-urlencoded"}, method="POST")
    try:
        with urllib.request.urlopen(request, timeout=15) as response:
            body = response.read()
            return response.status, (json.loads(body) if body else {})
    except urllib.error.HTTPError as exc:
        body = exc.read()
        try:
            return exc.code, json.loads(body)
        except ValueError:
            return exc.code, {}
    except (urllib.error.URLError, TimeoutError, OSError) as exc:
        raise CredentialUnavailable("The sign-in service did not answer") from exc


def _discovery(base=None):
    document = _get_json((base or DISCOVERY_URL))
    if not document.get("jwks_uri"):
        raise CredentialError("The sign-in service description is incomplete")
    return document


def _validate_id_token(id_token, *, audience, nonce, now, discovery):
    segments = str(id_token).split(".")
    if len(segments) != 3:
        raise CredentialError("The ID token is malformed")
    header = _decode_segment(segments[0], "ID token header")
    if header.get("alg") != "RS256":
        raise CredentialError("The ID token uses an unsupported signature algorithm")
    key = next((candidate for candidate in _get_json(discovery["jwks_uri"]).get("keys", [])
                if candidate.get("kid") == header.get("kid") and candidate.get("kty") == "RSA"), None)
    if key is None:
        raise CredentialError("The ID token names an unknown signing key")
    _rs256_verify(key, (segments[0] + "." + segments[1]).encode("ascii"), _b64url_decode(segments[2]))
    claims = _decode_segment(segments[1], "ID token claims")
    if claims.get("iss") != discovery.get("issuer", AUTHORITY):
        raise CredentialError("The ID token has the wrong issuer")
    audiences = claims.get("aud")
    if type(audiences) is str:
        audiences = [audiences]
    if (type(audiences) is not list or not audiences or
            any(type(value) is not str for value in audiences) or audience not in audiences):
        raise CredentialError("The ID token names a different client")
    # OIDC permits an audience array. With multiple audiences the authorized
    # party must identify this client; any supplied azp must also match it.
    if ((len(audiences) > 1 or "azp" in claims) and claims.get("azp") != audience):
        raise CredentialError("The ID token names a different authorized party")
    if type(claims.get("exp")) not in (int, float) or claims["exp"] <= now:
        raise CredentialError("The ID token is expired")
    if claims.get("nonce") != nonce:
        raise CredentialError("The ID token does not match this sign-in attempt")
    if not claims.get("sub"):
        raise CredentialError("The ID token has no subject")
    return claims


# --- login flow --------------------------------------------------------------


def _random_value():
    return _b64url(secrets.token_bytes(32))


class _CallbackHandler(BaseHTTPRequestHandler):
    result = None

    def do_GET(self):
        parsed = urllib.parse.urlparse(self.path)
        if parsed.path != CALLBACK_PATH or _CallbackHandler.result is not None:
            self.send_response(404)
            self.end_headers()
            return
        _CallbackHandler.result = dict(urllib.parse.parse_qsl(parsed.query))
        self.send_response(200)
        self.send_header("content-type", "text/plain; charset=utf-8")
        self.end_headers()
        self.wfile.write(b"Sign-in finished. You can close this page and return to the terminal.")

    def log_message(self, *args):
        pass


def begin_login(*, client_id=None, store="auto", root=None, authorize_url=None,
                token_url=None, discovery_url=None):
    """Start the loopback listener and return the sign-in attempt.

    `client_id` is the issued ID for a reauthorization; a first registration
    uses dynamic_agent_client. The attempt's `url` is for the system browser
    or the user; it contains no tokens.
    """
    _CallbackHandler.result = None
    server = HTTPServer(("127.0.0.1", 0), _CallbackHandler)
    port = server.server_address[1]
    state, nonce, verifier = _random_value(), _random_value(), _random_value()
    challenge = _b64url(hashlib.sha256(verifier.encode("ascii")).digest())
    redirect_uri = "http://127.0.0.1:%d%s" % (port, CALLBACK_PATH)
    params = {
        "response_type": "code", "redirect_uri": redirect_uri, "scope": SCOPES,
        "resource": RESOURCE, "state": state, "nonce": nonce,
        "code_challenge_method": "S256", "code_challenge": challenge,
        "ext_agent_host_id": host_id(root),
    }
    if client_id:
        params["client_id"] = client_id
    else:
        params["client_id"] = "dynamic_agent_client"
        params["agent_name_hint"] = AGENT_NAME
    url = (authorize_url or AUTHORIZE_URL) + "?" + urllib.parse.urlencode(params)
    return {"url": url, "state": state, "nonce": nonce, "verifier": verifier,
            "redirect_uri": redirect_uri, "client_id": client_id, "server": server,
            "store": store, "token_url": token_url or TOKEN_URL,
            "discovery_url": discovery_url or DISCOVERY_URL}


def begin_reauth(profile_id, *, root=None, authorize_url=None, token_url=None,
                 discovery_url=None):
    """Reauthorize an existing plan profile using its issued registration.

    The URL carries the retained id_token as a hint: it must never be logged
    or returned in a response — the browser is required.
    """
    profile = describe(profile_id, root=root)
    if profile["mode"] != "chatgpt_plan":
        raise InvalidSnapshot("Credential %s is not a ChatGPT plan profile" % profile_id)
    item = _store_for(profile, root).get(profile_id)
    attempt = begin_login(client_id=profile["client_id"], root=root,
                          authorize_url=authorize_url, token_url=token_url,
                          discovery_url=discovery_url)
    attempt["reauth_profile"] = profile_id
    attempt["url"] += "&id_token_hint=" + urllib.parse.quote(item["id_token"])
    return attempt


def _await_callback(attempt, timeout):
    deadline = time.monotonic() + timeout
    server = attempt["server"]
    server.timeout = 0.5
    try:
        while _CallbackHandler.result is None and time.monotonic() < deadline:
            server.handle_request()
        return _CallbackHandler.result
    finally:
        server.server_close()


def finish_login(attempt, *, label=None, timeout=CALLBACK_TIMEOUT_SECONDS, root=None):
    """Wait for the callback, validate the whole chain and store the profile."""
    from .credentials import add_chatgpt_profile, update_chatgpt_item
    result = _await_callback(attempt, timeout)
    if result is None:
        raise CredentialUnavailable("The browser did not return in time")
    if result.get("state") != attempt["state"]:
        raise CredentialError("The callback does not match this sign-in attempt")
    if result.get("error"):
        raise CredentialError("Sign-in was not completed: %s" % result["error"])
    issued = result.get("client_id")
    if attempt["client_id"]:
        if issued and issued != attempt["client_id"]:
            raise CredentialError("The callback names a different registration")
        issued = attempt["client_id"]
    if not issued:
        raise CredentialError("The callback did not issue a client registration")
    if not result.get("code"):
        raise CredentialError("The callback carried no authorization code")
    discovery = _discovery(attempt["discovery_url"])
    status, tokens = _post_form(attempt["token_url"], {
        "grant_type": "authorization_code", "client_id": issued, "code": result["code"],
        "code_verifier": attempt["verifier"], "redirect_uri": attempt["redirect_uri"],
        "resource": RESOURCE})
    if status != 200 or type(tokens) is not dict:
        raise CredentialError("The code exchange failed")
    for field in ("access_token", "refresh_token", "id_token"):
        if not tokens.get(field):
            raise CredentialError("The token response is incomplete")
    claims = _validate_id_token(tokens.get("id_token"), audience=issued,
                                nonce=attempt["nonce"], now=time.time(), discovery=discovery)
    granted = str(tokens.get("scope", "")).split()
    if PLAN_SCOPE not in granted:
        raise CredentialError("ChatGPT plan usage was not granted for this account")
    now = time.time()
    item = {"kind": "chatgpt_plan",
            "access_token": tokens["access_token"],
            "refresh_token": tokens["refresh_token"],
            "id_token": tokens["id_token"],
            "token_type": tokens.get("token_type", "Bearer"),
            "expires_at": now + int(tokens.get("expires_in", 3600)),
            "earliest_refresh_at": tokens.get("earliest_refresh_at"),
            "scopes": granted, "subject": claims["sub"], "issuer": claims["iss"],
            "saved_at": now}
    if attempt.get("reauth_profile"):
        return update_chatgpt_item(attempt["reauth_profile"], item, root=root)
    return add_chatgpt_profile(
        label=label, display=claims.get("email") or claims["sub"][:24],
        client_id=issued, item=item, store=attempt.get("store", "auto"), root=root)


# --- refresh ------------------------------------------------------------------


def _lock_path(root, profile_id):
    return (Path(root) if root else config_directory()) / "credentials" / (profile_id + ".refresh.lock")


def _acquire_refresh_lock(path):
    import fcntl
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    handle = open(path, "a+b")
    fcntl.flock(handle, fcntl.LOCK_EX)
    return handle


def _store_for(profile, root, run=None):
    return _store(profile["store"], root=root)


def _needs_sign_in(profile_id, root=None):
    document = _load_index(root)
    if profile_id in document["profiles"]:
        document["profiles"][profile_id]["needs_sign_in"] = True
        document["profiles"][profile_id]["updated_at"] = _now()
        _save_index(document, root)


def fresh_access_token(profile_id, *, root=None, run=None, discovery_url=None, token_url=None):
    """A usable access token, refreshing under a per-profile lock if needed.

    Refresh happens near expiry and never before earliest_refresh_at. The
    lock is re-read after acquisition because another process may already
    have refreshed; the replacement set is written in one store write.
    """
    lock = _acquire_refresh_lock(_lock_path(root or config_directory(), profile_id))
    try:
        profile = describe(profile_id, root=root)
        if profile["mode"] != "chatgpt_plan":
            raise InvalidSnapshot("Credential %s is not a ChatGPT plan profile" % profile_id)
        if profile.get("needs_sign_in"):
            raise CredentialUnavailable("This ChatGPT sign-in must be renewed")
        try:
            item = _store_for(profile, root).get(profile_id)
        except (NotFound, CredentialError) as exc:
            raise CredentialUnavailable("The stored plan token could not be read") from exc
        now = time.time()
        if item.get("expires_at", 0) - now > REFRESH_SKEW_SECONDS:
            return item["access_token"]
        earliest = item.get("earliest_refresh_at")
        if earliest and now < earliest:
            raise CredentialUnavailable("The plan token cannot refresh yet")
        status, tokens = _post_form(token_url or TOKEN_URL, {
            "grant_type": "refresh_token", "client_id": profile["client_id"],
            "refresh_token": item["refresh_token"], "resource": RESOURCE})
        if status != 200 or type(tokens) is not dict or not tokens.get("access_token"):
            if status in (400, 401) or (type(tokens) is dict and
                                        tokens.get("error") in ("invalid_grant", "invalid_client")):
                _needs_sign_in(profile_id, root)
                raise CredentialUnavailable("The ChatGPT sign-in was rejected; sign in again")
            raise CredentialUnavailable("The plan token refresh failed")
        updated = dict(item)
        updated.update({"access_token": tokens["access_token"],
                        "expires_at": now + int(tokens.get("expires_in", 3600)),
                        "saved_at": now})
        if tokens.get("earliest_refresh_at") is not None:
            updated["earliest_refresh_at"] = tokens["earliest_refresh_at"]
        if tokens.get("refresh_token"):
            updated["refresh_token"] = tokens["refresh_token"]
        if tokens.get("id_token"):
            updated["id_token"] = tokens["id_token"]
        if tokens.get("scope"):
            updated["scopes"] = str(tokens["scope"]).split()
        _store_for(profile, root).put(profile_id, updated)
        return updated["access_token"]
    finally:
        lock.close()


# --- logout --------------------------------------------------------------------


def revoke(profile_id, *, root=None, discovery_url=None, sleep=time.sleep):
    """Revoke the refresh token; returns 'confirmed' or 'unconfirmed'."""
    profile = describe(profile_id, root=root)
    item = _store_for(profile, root).get(profile_id)
    if not item.get("refresh_token"):
        return "unconfirmed"
    discovery = _discovery(discovery_url)
    endpoint = discovery.get("revocation_endpoint")
    if not endpoint:
        return "unconfirmed"
    fields = {"token": item["refresh_token"], "token_type_hint": "refresh_token",
              "client_id": profile["client_id"]}
    for attempt in range(REVOKE_RETRIES):
        try:
            status, _ = _post_form(endpoint, fields)
            if status == 200:
                return "confirmed"
            if status < 500:
                return "unconfirmed"
        except CredentialUnavailable:
            pass
        if attempt + 1 < REVOKE_RETRIES:
            sleep(REVOKE_BACKOFF_SECONDS * (attempt + 1))
    return "unconfirmed"


def logout(profile_id, *, root=None, **kwargs):
    """Revoke remotely then remove the profile; keeps client_id and host ID.

    Local removal always happens: an unreachable service or an already
    missing stored set reports 'unconfirmed', it must not keep the profile.
    """
    profile = describe(profile_id, root=root)
    if profile["mode"] != "chatgpt_plan":
        raise InvalidSnapshot("Credential %s is not a ChatGPT plan profile" % profile_id)
    try:
        outcome = revoke(profile_id, root=root, **kwargs)
    except (CredentialError, CredentialUnavailable, NotFound):
        outcome = "unconfirmed"
    from .credentials import remove
    removed = remove(profile_id, root=root)
    return {"profile": removed, "revocation": outcome}
