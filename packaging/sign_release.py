#!/usr/bin/env python3
"""Generate release signing keys and sign release manifests for `harness update`.

Examples:
  # Generate a new RSA-3072 release signing keypair (keep private key offline):
  .venv/bin/python packaging/sign_release.py keygen \\
    --public dist/release.jwk --private /secure/path/release-private.jwk --bits 3072

  # Sign a built package for macOS arm64 or Ubuntu arm64/x86_64:
  .venv/bin/python packaging/sign_release.py sign \\
    --private /secure/path/release-private.jwk \\
    --package dist/maxcode_0.1.0_arm64.deb \\
    --release 0.1.0 --platform linux-arm64 \\
    --manifest dist/maxcode_0.1.0_arm64.manifest.json
"""

import argparse
import json
import sys
from pathlib import Path
from typing import Optional, Sequence

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT / "src") not in sys.path:
    sys.path.insert(0, str(ROOT / "src"))

from harness_runtime import VERSION  # noqa: E402
from harness_runtime.release_sign import (  # noqa: E402
    SUPPORTED_RELEASE_PLATFORMS,
    create_signed_manifest,
    write_keypair,
)
from harness_runtime.release_verify import ReleaseError  # noqa: E402
from harness_runtime.store import RUNTIME_FORMAT  # noqa: E402


def _parse_args(argv: Optional[Sequence[str]] = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Maxcode release signing utility.")
    sub = parser.add_subparsers(dest="command", required=True)

    keygen = sub.add_parser("keygen", help="Generate a new RSA release signing keypair.")
    keygen.add_argument("--public", type=Path, required=True, help="Output path for public release.jwk (0600).")
    keygen.add_argument("--private", type=Path, required=True, help="Output path for private JWK (0600).")
    keygen.add_argument("--bits", type=int, default=3072, help="RSA key size in bits (2048–4096, default: 3072).")

    sign = sub.add_parser("sign", help="Create and sign a release manifest for a package.")
    sign.add_argument("--private", type=Path, required=True, help="Path to private signing JWK (0600).")
    sign.add_argument("--package", type=Path, required=True, help="Path to built package archive (.deb, .tar.gz).")
    sign.add_argument("--release", default=VERSION, help="Numeric dotted release version (default: %s)." % VERSION)
    sign.add_argument("--platform", required=True, choices=SUPPORTED_RELEASE_PLATFORMS, help="Target platform.")
    sign.add_argument("--runtime-format", type=int, default=RUNTIME_FORMAT, help="Runtime format version.")
    sign.add_argument("--manifest", type=Path, required=True, help="Output path for signed manifest JSON.")
    sign.add_argument("--signature", type=Path, default=None, help="Output path for signature (default: <manifest>.sig).")
    return parser.parse_args(argv)


def main(argv: Optional[Sequence[str]] = None) -> int:
    args = _parse_args(argv)
    try:
        if args.command == "keygen":
            result = write_keypair(args.public, args.private, bits=args.bits)
        else:
            result = create_signed_manifest(
                args.package,
                release=args.release,
                platform=args.platform,
                private_key_path=args.private,
                manifest_path=args.manifest,
                signature_path=args.signature,
                runtime_format=args.runtime_format,
            )
        print(json.dumps(result, indent=2, sort_keys=True))
        return 0
    except ReleaseError as exc:
        print("Error: %s" % exc, file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
