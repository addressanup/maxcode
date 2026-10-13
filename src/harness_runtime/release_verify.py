"""P2 update verification: signed release manifests gated before install.

The package mechanism owns install/uninstall; this gate is what must pass
first — a valid RS256 signature over the release manifest from the user's
release key, a matching package digest, a compatible platform and a
non-downgrade runtime format, and no unsettled work in the state.
"""

import base64
import hashlib
import json
import os
import platform
import secrets
import stat
import sys
from pathlib import Path

from harness_state import Conflict, InvalidSnapshot, StateError
from . import VERSION
from .control import state_directory
from .state_removal import _tasks
from .store import RUNTIME_FORMAT

_RELEASE_KEY = "release.jwk"

_RSA_PKCS1_SHA256_PREFIX = bytes.fromhex("3031300d060960864801650304020105000420")


class ReleaseError(StateError):
    code = "release_error"


class ReleaseKeyMissing(ReleaseError):
    code = "release_key_missing"


def _b64url(data):
    if type(data) is not str or not data or len(data) > 4096:
        raise InvalidSnapshot("Release key fields must be bounded base64url strings")
    try:
        return int.from_bytes(
            base64.b64decode(data + "=" * (-len(data) % 4), altchars=b"-_", validate=True), "big")
    except ValueError:
        raise InvalidSnapshot("Release key fields are not base64url")


def _read_key(path):
    info = path.lstat()
    if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077:
        raise ReleaseError("The release key must be a regular file owned by this user (mode 0600)")
    try:
        document = json.loads(path.read_text(encoding="utf-8"))
    except (ValueError, OSError) as exc:
        raise ReleaseError("The release key is not readable JSON") from exc
    if type(document) is not dict or document.get("kty") != "RSA":
        raise ReleaseError("The release key must be an RSA JWK")
    n, e = _b64url(document.get("n")), _b64url(document.get("e"))
    if not 2047 < n.bit_length() <= 8192 or e < 3 or not e & 1:
        raise ReleaseError("The release key is not an acceptable RSA public key")
    return n, e


def load_release_key(directory):
    """The user's pinned release key: JWK {kty:RSA, n, e} at state/release.jwk."""
    path = Path(directory) / _RELEASE_KEY
    if not path.exists():
        raise ReleaseKeyMissing(
            "No release key is pinned; install the release key as release.jwk in the state directory")
    return _read_key(path)


def _rs256_verify(n, e, message, signature):
    if not 0 < len(signature) * 8 <= n.bit_length() + 7:
        return False
    decoded = pow(int.from_bytes(signature, "big"), e, n)
    width = (n.bit_length() + 7) // 8
    encoded = decoded.to_bytes(width, "big")
    digest = hashlib.sha256(message).digest()
    expected = (b"\x00\x01" + b"\xff" * (width - len(digest) - len(_RSA_PKCS1_SHA256_PREFIX) - 3)
                + b"\x00" + _RSA_PKCS1_SHA256_PREFIX + digest)
    return secrets.compare_digest(encoded, expected)


def _platform():
    machine = {"arm64": "arm64", "aarch64": "arm64", "x86_64": "x86_64",
               "AMD64": "x86_64"}.get(platform.machine(), platform.machine())
    return "%s-%s" % (sys.platform, machine)


def _version_tuple(value):
    if type(value) is not str or not value:
        raise ReleaseError("The release manifest version is missing")
    parts = value.split(".")
    if not parts or any(not part.isdigit() for part in parts) or len(parts) > 4:
        raise ReleaseError("The release manifest version is not numeric dotted form")
    return tuple(int(part) for part in parts)


def verify_release(directory, manifest_path, package_path, signature_path=None, key_path=None):
    """Verify a signed release manifest against the package and this state."""
    try:
        directory = state_directory(directory, create=False)
    except FileNotFoundError:
        directory = None
    if key_path is not None:
        n, e = _read_key(Path(key_path))
    elif directory is not None:
        n, e = load_release_key(directory)
    else:
        raise ReleaseKeyMissing("No state directory and no --key release key was given")
    manifest_path, package_path = Path(manifest_path), Path(package_path)
    signature_path = Path(signature_path) if signature_path else \
        manifest_path.with_name(manifest_path.name + ".sig")
    try:
        manifest_bytes = manifest_path.read_bytes()
        signature_text = signature_path.read_text(encoding="utf-8").strip()
    except OSError as exc:
        raise ReleaseError("The release manifest or signature could not be read") from exc
    try:
        signature = base64.b64decode(signature_text, validate=True)
    except ValueError:
        raise ReleaseError("The release signature is not base64")
    if not _rs256_verify(n, e, manifest_bytes, signature):
        raise ReleaseError("The release signature does not verify")
    try:
        manifest = json.loads(manifest_bytes)
    except ValueError:
        raise ReleaseError("The release manifest is not readable JSON")
    if type(manifest) is not dict or manifest.get("schema") != 1:
        raise ReleaseError("The release manifest is not a supported document")
    if manifest.get("platform") != _platform():
        raise ReleaseError("This package targets %r, not %s" % (manifest.get("platform"), _platform()))
    release = _version_tuple(manifest.get("release"))
    if release <= _version_tuple(VERSION):
        raise ReleaseError("Release %s is not newer than the installed %s" % (manifest["release"], VERSION))
    fmt = manifest.get("runtime_format")
    if type(fmt) is not int or fmt < RUNTIME_FORMAT:
        raise ReleaseError("Release %s writes runtime format %r, below the current %d"
                           % (manifest["release"], fmt, RUNTIME_FORMAT))
    expected = manifest.get("package_sha256")
    if type(expected) is not str or len(expected) != 64:
        raise ReleaseError("The release manifest does not pin a package digest")
    digest = hashlib.sha256()
    try:
        with package_path.open("rb") as package:
            for block in iter(lambda: package.read(1 << 20), b""):
                digest.update(block)
    except OSError as exc:
        raise ReleaseError("The package could not be read") from exc
    if not secrets.compare_digest(digest.hexdigest(), expected.lower()):
        raise ReleaseError("The package does not match the signed digest")
    if directory is not None:
        tasks = _tasks(directory)
        if tasks["incompatible"]:
            raise Conflict("Update is blocked: stored state is not readable by this binary")
        if tasks["active"]:
            raise Conflict("Update is blocked: %d task(s) are not settled" % tasks["active"])
    return {"verified": True, "release": manifest["release"], "platform": manifest["platform"],
            "runtime_format": fmt, "package_sha256": expected.lower(),
            "manifest": str(manifest_path), "signature": str(signature_path),
            "package": str(package_path),
            "install": "verification only — install through the package mechanism"}
