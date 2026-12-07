"""Release key generation and detached RS256 manifest signing for `harness update`.

Produces `release.jwk` public keys, owner-only private signing keys, and
detached RSASSA-PKCS1-v1_5 SHA-256 signatures matching `release_verify.py`.
Uses standard `openssl` for RSA key generation and pure Python for JWK
serialization and deterministic PKCS#1 v1.5 signing.
"""

import base64
import hashlib
import json
import os
import re
import shutil
import stat
import subprocess
import tempfile
from pathlib import Path
from typing import Any, Optional

from . import VERSION
from .release_verify import (
    _RSA_PKCS1_SHA256_PREFIX,
    ReleaseError,
    _b64url,
    _rs256_verify,
    _version_tuple,
)
from .store import RUNTIME_FORMAT

SUPPORTED_RELEASE_PLATFORMS = ("darwin-arm64", "linux-arm64", "linux-x86_64")


def _b64url_encode_int(value: int) -> str:
    if value <= 0:
        raise ReleaseError("RSA integer parameter must be positive")
    width = (value.bit_length() + 7) // 8
    return base64.urlsafe_b64encode(value.to_bytes(width, "big")).rstrip(b"=").decode("ascii")


def _key_id(n_b64: str, e_b64: str) -> str:
    # RFC 7638 JWK thumbprint (SHA-256 over canonical {"e","kty","n"}).
    canonical = json.dumps({"e": e_b64, "kty": "RSA", "n": n_b64}, separators=(",", ":"), sort_keys=True)
    digest = hashlib.sha256(canonical.encode("ascii")).digest()
    return base64.urlsafe_b64encode(digest).rstrip(b"=").decode("ascii")


def _write_private_file(path: Path, data: bytes) -> None:
    """Write a file atomically with strict 0600 permissions from creation."""
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(".%s.tmp.%d" % (path.name, os.getpid()))
    fd = os.open(str(tmp), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    try:
        os.write(fd, data)
        os.fsync(fd)
    finally:
        os.close(fd)
    os.replace(str(tmp), str(path))


def _parse_openssl_hex_field(text: str, label: str) -> int:
    pattern = re.compile(r"^%s:\s*\n((?:[ \t]+[0-9a-fA-F:]+\n)+)" % re.escape(label), re.MULTILINE)
    match = pattern.search(text)
    if not match:
        raise ReleaseError("Could not parse RSA %s from openssl output" % label)
    hex_digits = re.sub(r"[^0-9a-fA-F]", "", match.group(1))
    if not hex_digits:
        raise ReleaseError("Empty RSA %s in openssl output" % label)
    return int(hex_digits, 16)


def _parse_openssl_exponent(text: str) -> int:
    match = re.search(r"^publicExponent:\s*(\d+)\b", text, re.MULTILINE)
    if not match:
        raise ReleaseError("Could not parse RSA publicExponent from openssl output")
    return int(match.group(1))


def generate_keypair(bits: int = 2048) -> tuple[dict[str, Any], dict[str, Any]]:
    """Generate an RSA keypair and return (public_jwk, private_jwk)."""
    if type(bits) is not int or not 2048 <= bits <= 4096:
        raise ReleaseError("RSA key size must be between 2048 and 4096 bits")
    openssl = shutil.which("openssl") or "/usr/bin/openssl"
    if not os.access(openssl, os.X_OK):
        raise ReleaseError("openssl executable not found for RSA key generation")
    with tempfile.TemporaryDirectory(prefix="maxcode-keygen-") as temporary:
        pem_path = Path(temporary) / "key.pem"
        gen = subprocess.run(
            [openssl, "genrsa", "-out", str(pem_path), str(bits)],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            timeout=60,
            check=False,
        )
        if gen.returncode != 0:
            raise ReleaseError("openssl genrsa failed: %s" % gen.stderr.decode("utf-8", "replace").strip())
        inspect = subprocess.run(
            [openssl, "rsa", "-in", str(pem_path), "-text", "-noout"],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            timeout=30,
            check=False,
        )
        if inspect.returncode != 0:
            raise ReleaseError("openssl rsa inspect failed: %s" % inspect.stderr.decode("utf-8", "replace").strip())
        text = inspect.stdout.decode("utf-8", "replace")
    n = _parse_openssl_hex_field(text, "modulus")
    e = _parse_openssl_exponent(text)
    d = _parse_openssl_hex_field(text, "privateExponent")
    if not 2047 < n.bit_length() <= 8192 or e < 3 or not (e & 1):
        raise ReleaseError("Generated RSA key parameters failed validation")
    n_b64 = _b64url_encode_int(n)
    e_b64 = _b64url_encode_int(e)
    d_b64 = _b64url_encode_int(d)
    kid = _key_id(n_b64, e_b64)
    public_jwk = {"kty": "RSA", "alg": "RS256", "use": "sig", "kid": kid, "n": n_b64, "e": e_b64}
    private_jwk = dict(public_jwk, d=d_b64)
    return public_jwk, private_jwk


def write_keypair(public_path: Path, private_path: Path, *, bits: int = 2048) -> dict[str, Any]:
    """Generate and write 0600 public/private release JWK files."""
    public_jwk, private_jwk = generate_keypair(bits=bits)
    _write_private_file(Path(public_path), (json.dumps(public_jwk, indent=2, sort_keys=True) + "\n").encode("utf-8"))
    _write_private_file(Path(private_path), (json.dumps(private_jwk, indent=2, sort_keys=True) + "\n").encode("utf-8"))
    return {
        "kid": public_jwk["kid"],
        "bits": bits,
        "public_path": str(public_path),
        "private_path": str(private_path),
    }


def read_private_key(path: Path) -> tuple[int, int, int]:
    """Load an owner-only (0600) RSA private JWK as (n, e, d)."""
    path = Path(path)
    try:
        info = path.lstat()
    except OSError as exc:
        raise ReleaseError("The private release key could not be accessed") from exc
    if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077:
        raise ReleaseError("The private release key must be a regular file owned by this user (mode 0600)")
    try:
        document = json.loads(path.read_text(encoding="utf-8"))
    except (ValueError, OSError) as exc:
        raise ReleaseError("The private release key is not readable JSON") from exc
    if type(document) is not dict or document.get("kty") != "RSA":
        raise ReleaseError("The private release key must be an RSA JWK")
    n = _b64url(document.get("n"))
    e = _b64url(document.get("e"))
    d = _b64url(document.get("d"))
    if not 2047 < n.bit_length() <= 8192 or e < 3 or not (e & 1) or d <= 1:
        raise ReleaseError("The private release key parameters are invalid")
    return n, e, d


def rs256_sign(n: int, e: int, d: int, message: bytes) -> bytes:
    """Produce a raw RSASSA-PKCS1-v1_5 SHA-256 signature and self-verify it."""
    width = (n.bit_length() + 7) // 8
    digest = hashlib.sha256(message).digest()
    pad_len = width - len(digest) - len(_RSA_PKCS1_SHA256_PREFIX) - 3
    if pad_len < 8:
        raise ReleaseError("RSA modulus is too small for RS256")
    encoded = b"\x00\x01" + (b"\xff" * pad_len) + b"\x00" + _RSA_PKCS1_SHA256_PREFIX + digest
    signature = pow(int.from_bytes(encoded, "big"), d, n).to_bytes(width, "big")
    if not _rs256_verify(n, e, message, signature):
        raise ReleaseError("Self-verification failed: private key does not match public modulus/exponent")
    return signature


def sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with Path(path).open("rb") as handle:
        for chunk in iter(lambda: handle.read(1 << 20), b""):
            digest.update(chunk)
    return digest.hexdigest()


def create_signed_manifest(
    package_path: Path,
    *,
    release: str = VERSION,
    platform: str,
    private_key_path: Path,
    manifest_path: Path,
    signature_path: Optional[Path] = None,
    runtime_format: int = RUNTIME_FORMAT,
) -> dict[str, Any]:
    """Create a schema-1 release manifest and detached RS256 `.sig` file."""
    _version_tuple(release)
    if platform not in SUPPORTED_RELEASE_PLATFORMS:
        raise ReleaseError(
            "Unsupported release platform %r; expected one of %s"
            % (platform, ", ".join(SUPPORTED_RELEASE_PLATFORMS))
        )
    if type(runtime_format) is not int or runtime_format < 1:
        raise ReleaseError("runtime_format must be a positive integer")
    package_path = Path(package_path)
    if not package_path.is_file():
        raise ReleaseError("Package file does not exist: %s" % package_path)
    n, e, d = read_private_key(private_key_path)
    digest = sha256_file(package_path)
    manifest = {
        "schema": 1,
        "release": release,
        "platform": platform,
        "runtime_format": runtime_format,
        "package_sha256": digest,
    }
    manifest_bytes = (json.dumps(manifest, indent=2, sort_keys=True) + "\n").encode("utf-8")
    signature = rs256_sign(n, e, d, manifest_bytes)
    manifest_path = Path(manifest_path)
    sig_path = (
        Path(signature_path)
        if signature_path is not None
        else manifest_path.with_name(manifest_path.name + ".sig")
    )
    manifest_path.parent.mkdir(parents=True, exist_ok=True)
    sig_path.parent.mkdir(parents=True, exist_ok=True)
    manifest_path.write_bytes(manifest_bytes)
    sig_path.write_text(base64.b64encode(signature).decode("ascii") + "\n", encoding="utf-8")
    return {
        "manifest": manifest,
        "manifest_path": str(manifest_path),
        "signature_path": str(sig_path),
        "package_sha256": digest,
    }
