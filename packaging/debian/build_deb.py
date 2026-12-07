#!/usr/bin/env python3
"""Build reproducible Ubuntu .deb packages (arm64 and amd64) for Maxcode.

Pure Python stdlib implementation (no `dpkg-deb` binary needed), so packages
can be built and verified on macOS or Linux. Ships the narrow AppArmor profile
`/etc/apparmor.d/maxcode-bwrap` so bubblewrap works on Ubuntu 24.04/26.04.

Example:
  .venv/bin/python packaging/debian/build_deb.py --arch arm64 --output-dir dist
  .venv/bin/python packaging/debian/build_deb.py --arch amd64 --output-dir dist
"""

import argparse
import gzip
import hashlib
import io
import json
import sys
import tarfile
from pathlib import Path
from typing import Any, Optional, Sequence

ROOT = Path(__file__).resolve().parent.parent.parent
if str(ROOT / "src") not in sys.path:
    sys.path.insert(0, str(ROOT / "src"))

from harness_runtime import VERSION  # noqa: E402
from harness_runtime.release_sign import create_signed_manifest, sha256_file  # noqa: E402
from harness_runtime.store import RUNTIME_FORMAT  # noqa: E402

DEBIAN_ARCH_TO_PLATFORM = {
    "arm64": "linux-arm64",
    "amd64": "linux-x86_64",
}
SOURCE_PACKAGES = ("harness_state", "harness_runtime", "harness_agent")
BUILD_EPOCH = 1760000000  # Deterministic tar/ar mtime for reproducible builds.

HARNESS_LAUNCHER = """#!/usr/bin/python3
import sys

sys.path.insert(0, "/usr/lib/maxcode/src")
from harness_runtime.cli import main

raise SystemExit(main())
"""

MAXCODE_LAUNCHER = """#!/usr/bin/python3
import sys

sys.path.insert(0, "/usr/lib/maxcode/src")
from harness_runtime.ux_cli import main

raise SystemExit(main())
"""

POSTINST_SCRIPT = """#!/bin/sh
set -e
if [ "$1" = "configure" ]; then
    if command -v apparmor_parser >/dev/null 2>&1 && [ -d /sys/kernel/security/apparmor ]; then
        apparmor_parser -r -T -W /etc/apparmor.d/maxcode-bwrap || true
    fi
fi
exit 0
"""

PRERM_SCRIPT = """#!/bin/sh
set -e
if [ "$1" = "remove" ] || [ "$1" = "purge" ]; then
    echo "maxcode: user state, credentials, and Git workspaces are preserved." >&2
    echo "maxcode: run 'harness state remove' before uninstalling if you want to delete saved state." >&2
fi
exit 0
"""


def _ar_member(name: str, payload: bytes) -> bytes:
    header = (
        "%-16s%-12d%-6d%-6d%-8o%-10d`\n"
        % (name, BUILD_EPOCH, 0, 0, 0o100644, len(payload))
    ).encode("ascii")
    if len(header) != 60:
        raise ValueError("Invalid ar member header length: %d" % len(header))
    padding = b"\n" if len(payload) % 2 == 1 else b""
    return header + payload + padding


def _tar_gz_from_entries(entries: Sequence[tuple[str, bytes, int]]) -> bytes:
    """Create a deterministic gzipped tar archive from (arcname, data, mode) tuples."""
    buf = io.BytesIO()
    with gzip.GzipFile(filename="", mode="wb", fileobj=buf, mtime=BUILD_EPOCH) as gz:
        with tarfile.open(fileobj=gz, mode="w", format=tarfile.GNU_FORMAT) as tar:
            created_dirs: set[str] = set()
            for arcname, data, mode in sorted(entries, key=lambda item: item[0]):
                parts = arcname.strip("/").split("/")
                for depth in range(1, len(parts)):
                    dir_path = "./" + "/".join(parts[:depth]) + "/"
                    if dir_path not in created_dirs:
                        created_dirs.add(dir_path)
                        dinfo = tarfile.TarInfo(name=dir_path)
                        dinfo.type = tarfile.DIRTYPE
                        dinfo.mode = 0o755
                        dinfo.mtime = BUILD_EPOCH
                        dinfo.uid = 0
                        dinfo.gid = 0
                        dinfo.uname = "root"
                        dinfo.gname = "root"
                        tar.addfile(dinfo)
                member_name = "./" + arcname.lstrip("/")
                info = tarfile.TarInfo(name=member_name)
                info.size = len(data)
                info.mode = mode
                info.mtime = BUILD_EPOCH
                info.uid = 0
                info.gid = 0
                info.uname = "root"
                info.gname = "root"
                tar.addfile(info, io.BytesIO(data))
    return buf.getvalue()


def _collect_source_files(repo_root: Path) -> list[tuple[str, bytes, int]]:
    entries: list[tuple[str, bytes, int]] = []
    src_root = repo_root / "src"
    for pkg in SOURCE_PACKAGES:
        pkg_dir = src_root / pkg
        if not pkg_dir.is_dir():
            raise FileNotFoundError("Missing source package directory: %s" % pkg_dir)
        for path in sorted(pkg_dir.rglob("*")):
            if not path.is_file():
                continue
            if "__pycache__" in path.parts or path.suffix in (".pyc", ".pyo"):
                continue
            rel = path.relative_to(src_root).as_posix()
            entries.append(("usr/lib/maxcode/src/" + rel, path.read_bytes(), 0o644))
    return entries


def build_deb(
    arch: str,
    output_dir: Path,
    *,
    version: str = VERSION,
    repo_root: Path = ROOT,
    release_key_path: Optional[Path] = None,
    private_key_path: Optional[Path] = None,
) -> dict[str, Any]:
    """Build one Ubuntu `.deb` package and optionally sign its release manifest."""
    if arch not in DEBIAN_ARCH_TO_PLATFORM:
        raise ValueError("Unsupported Debian architecture: %s" % arch)
    repo_root = Path(repo_root)
    output_dir = Path(output_dir)
    output_dir.mkdir(parents=True, exist_ok=True)

    apparmor_profile = (
        repo_root / "packaging" / "debian" / "apparmor" / "maxcode-bwrap"
    ).read_bytes()
    data_entries = _collect_source_files(repo_root)
    data_entries.append(("usr/bin/harness", HARNESS_LAUNCHER.encode("utf-8"), 0o755))
    data_entries.append(("usr/bin/maxcode", MAXCODE_LAUNCHER.encode("utf-8"), 0o755))
    data_entries.append(("etc/apparmor.d/maxcode-bwrap", apparmor_profile, 0o644))
    readme = repo_root / "README.md"
    if readme.is_file():
        data_entries.append(("usr/share/doc/maxcode/README.md", readme.read_bytes(), 0o644))
    if release_key_path is not None:
        data_entries.append(
            ("usr/share/maxcode/release.jwk", Path(release_key_path).read_bytes(), 0o600)
        )

    installed_kb = max(1, (sum(len(blob) for _, blob, _ in data_entries) + 1023) // 1024)
    md5_lines = [
        "%s  %s\n" % (hashlib.md5(blob).hexdigest(), arcname.lstrip("/"))
        for arcname, blob, _ in sorted(data_entries, key=lambda item: item[0])
    ]
    control_text = (
        "Package: maxcode\n"
        "Version: %s\n"
        "Section: devel\n"
        "Priority: optional\n"
        "Architecture: %s\n"
        "Installed-Size: %d\n"
        "Depends: python3 (>= 3.12), python3-jsonschema (>= 4.10), git, bubblewrap\n"
        "Maintainer: Maxcode Contributors <maintainers@maxcode.invalid>\n"
        "Homepage: https://github.com/addressanup/maxcode\n"
        "Description: Local-first CLI coding harness with durable sessions and sandboxing\n"
        " Maxcode supervises built-in and external coding agents locally with SQLite\n"
        " state, Git worktrees, OS sandboxing, and candidate-bound verification.\n"
        " Free open-source local software; model-provider usage is billed separately\n"
        " by the user's chosen provider. Target Linux profiles: Ubuntu 24.04/26.04 LTS.\n"
    ) % (version, arch, installed_kb)

    control_entries = [
        ("control", control_text.encode("utf-8"), 0o644),
        ("conffiles", b"/etc/apparmor.d/maxcode-bwrap\n", 0o644),
        ("md5sums", "".join(md5_lines).encode("utf-8"), 0o644),
        ("postinst", POSTINST_SCRIPT.encode("utf-8"), 0o755),
        ("prerm", PRERM_SCRIPT.encode("utf-8"), 0o755),
    ]

    control_tar = _tar_gz_from_entries(control_entries)
    data_tar = _tar_gz_from_entries(data_entries)
    deb_bytes = (
        b"!<arch>\n"
        + _ar_member("debian-binary", b"2.0\n")
        + _ar_member("control.tar.gz", control_tar)
        + _ar_member("data.tar.gz", data_tar)
    )
    deb_path = output_dir / ("maxcode_%s_%s.deb" % (version, arch))
    deb_path.write_bytes(deb_bytes)

    result: dict[str, Any] = {
        "package_path": str(deb_path),
        "arch": arch,
        "platform": DEBIAN_ARCH_TO_PLATFORM[arch],
        "version": version,
        "runtime_format": RUNTIME_FORMAT,
        "size_bytes": len(deb_bytes),
        "package_sha256": sha256_file(deb_path),
        "file_count": len(data_entries),
    }
    if private_key_path is not None:
        manifest_path = output_dir / ("maxcode_%s_%s.manifest.json" % (version, arch))
        signed = create_signed_manifest(
            deb_path,
            release=version,
            platform=DEBIAN_ARCH_TO_PLATFORM[arch],
            private_key_path=private_key_path,
            manifest_path=manifest_path,
        )
        result["manifest_path"] = signed["manifest_path"]
        result["signature_path"] = signed["signature_path"]
    return result


def _parse_args(argv: Optional[Sequence[str]] = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Build Ubuntu .deb packages for Maxcode.")
    parser.add_argument(
        "--arch",
        action="append",
        choices=("arm64", "amd64"),
        help="Target Debian architecture (may be repeated; default: both arm64 and amd64).",
    )
    parser.add_argument("--version", default=VERSION, help="Package version (default: %s)." % VERSION)
    parser.add_argument("--output-dir", type=Path, default=Path("dist"), help="Output directory (default: dist).")
    parser.add_argument("--release-key", type=Path, default=None, help="Optional public release.jwk to bundle.")
    parser.add_argument("--sign-key", type=Path, default=None, help="Optional private signing JWK to emit signed manifests.")
    return parser.parse_args(argv)


def main(argv: Optional[Sequence[str]] = None) -> int:
    args = _parse_args(argv)
    arches = args.arch or ["arm64", "amd64"]
    built = [
        build_deb(
            arch,
            args.output_dir,
            version=args.version,
            release_key_path=args.release_key,
            private_key_path=args.sign_key,
        )
        for arch in arches
    ]
    print(json.dumps({"packages": built}, indent=2, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
