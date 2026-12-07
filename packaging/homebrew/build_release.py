#!/usr/bin/env python3
"""Build reproducible macOS release tarballs and a Homebrew formula for Maxcode.

Target profile: Apple Silicon macOS (darwin-arm64) using Homebrew `python@3.12`
(avoiding Python 3.11's October 2027 end-of-life).

Examples:
  .venv/bin/python packaging/homebrew/build_release.py --output-dir dist
  .venv/bin/python packaging/homebrew/build_release.py \\
    --output-dir dist --version 0.1.0 \\
    --url https://github.com/addressanup/maxcode/releases/download/v0.1.0/maxcode-0.1.0.tar.gz \\
    --sign-key /secure/path/release-private.jwk
"""

import argparse
import gzip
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

SOURCE_PACKAGES = ("harness_state", "harness_runtime", "harness_agent")
TOP_LEVEL_FILES = ("pyproject.toml", "constraints.txt", "README.md")
BUILD_EPOCH = 1760000000
DEFAULT_HOMEPAGE = "https://github.com/addressanup/maxcode"


def _collect_release_files(
    repo_root: Path,
    prefix: str,
    *,
    release_key_path: Optional[Path] = None,
    wheelhouse_dir: Optional[Path] = None,
) -> list[tuple[str, bytes, int]]:
    entries: list[tuple[str, bytes, int]] = []
    for filename in TOP_LEVEL_FILES:
        path = repo_root / filename
        if path.is_file():
            entries.append(("%s/%s" % (prefix, filename), path.read_bytes(), 0o644))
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
            rel = path.relative_to(repo_root).as_posix()
            entries.append(("%s/%s" % (prefix, rel), path.read_bytes(), 0o644))
    if release_key_path is not None:
        entries.append(("%s/release.jwk" % prefix, Path(release_key_path).read_bytes(), 0o600))
    if wheelhouse_dir is not None:
        wheel_root = Path(wheelhouse_dir)
        if not wheel_root.is_dir():
            raise FileNotFoundError("Wheelhouse directory does not exist: %s" % wheel_root)
        for wheel in sorted(wheel_root.glob("*.whl")):
            entries.append(("%s/vendor/wheels/%s" % (prefix, wheel.name), wheel.read_bytes(), 0o644))
    return entries


def _write_reproducible_tar_gz(path: Path, entries: Sequence[tuple[str, bytes, int]]) -> None:
    buf = io.BytesIO()
    with gzip.GzipFile(filename="", mode="wb", fileobj=buf, mtime=BUILD_EPOCH) as gz:
        with tarfile.open(fileobj=gz, mode="w", format=tarfile.GNU_FORMAT) as tar:
            for arcname, data, mode in sorted(entries, key=lambda item: item[0]):
                info = tarfile.TarInfo(name=arcname)
                info.size = len(data)
                info.mode = mode
                info.mtime = BUILD_EPOCH
                info.uid = 0
                info.gid = 0
                info.uname = "root"
                info.gname = "root"
                tar.addfile(info, io.BytesIO(data))
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(buf.getvalue())


def render_formula(
    *,
    version: str,
    url: str,
    sha256: str,
    homepage: str = DEFAULT_HOMEPAGE,
    has_vendored_wheels: bool = False,
    has_release_key: bool = False,
) -> str:
    """Render a Homebrew Ruby formula targeting Apple Silicon macOS + Python 3.12."""
    if has_vendored_wheels:
        install_step = (
            '    system venv_pip, "install", "--no-build-isolation", "--no-index",\n'
            '           "--find-links", buildpath/"vendor/wheels",\n'
            '           "-c", buildpath/"constraints.txt", buildpath'
        )
    else:
        install_step = (
            '    system venv_pip, "install", "-c", buildpath/"constraints.txt", buildpath'
        )
    key_step = ""
    if has_release_key:
        key_step = (
            '\n    (pkgshare).install "release.jwk"\n'
            '    chmod 0600, pkgshare/"release.jwk"'
        )
    return (
        "class Maxcode < Formula\n"
        '  include Language::Python::Virtualenv\n\n'
        '  desc "Local-first CLI coding harness with durable sessions and sandboxing"\n'
        '  homepage "%s"\n'
        '  url "%s"\n'
        '  sha256 "%s"\n'
        '  version "%s"\n\n'
        "  depends_on :macos\n"
        "  depends_on arch: :arm64\n"
        '  depends_on "python@3.12"\n\n'
        "  def install\n"
        '    venv = virtualenv_create(libexec, "python3.12")\n'
        '    venv_pip = libexec/"bin/pip"\n'
        "%s\n"
        '    bin.install_symlink libexec/"bin/harness"\n'
        '    bin.install_symlink libexec/"bin/maxcode"%s\n'
        "  end\n\n"
        "  def caveats\n"
        "    <<~EOS\n"
        "      Maxcode is free, open-source local software. Model-provider usage is billed\n"
        "      separately by your chosen provider.\n\n"
        "      Run `harness doctor` to verify Xcode, Seatbelt sandboxing, and credentials.\n"
        "      On macOS, keep repositories outside protected folders (Desktop/Documents)\n"
        "      or grant background-service privacy access before enabling the launchd service.\n"
        "    EOS\n"
        "  end\n\n"
        "  test do\n"
        '    output = shell_output("#{bin}/harness --state-dir #{testpath}/state doctor")\n'
        '    assert_match \'"command": "doctor"\', output\n'
        "  end\n"
        "end\n"
    ) % (homepage, url, sha256, version, install_step, key_step)


def build_homebrew_release(
    output_dir: Path,
    *,
    version: str = VERSION,
    url: Optional[str] = None,
    homepage: str = DEFAULT_HOMEPAGE,
    repo_root: Path = ROOT,
    release_key_path: Optional[Path] = None,
    private_key_path: Optional[Path] = None,
    wheelhouse_dir: Optional[Path] = None,
) -> dict[str, Any]:
    """Build the macOS tarball, render `maxcode.rb`, and optionally sign the manifest."""
    repo_root = Path(repo_root)
    output_dir = Path(output_dir)
    output_dir.mkdir(parents=True, exist_ok=True)
    prefix = "maxcode-%s" % version
    tarball_path = output_dir / ("%s.tar.gz" % prefix)
    entries = _collect_release_files(
        repo_root,
        prefix,
        release_key_path=release_key_path,
        wheelhouse_dir=wheelhouse_dir,
    )
    _write_reproducible_tar_gz(tarball_path, entries)
    digest = sha256_file(tarball_path)
    release_url = url or (
        "%s/releases/download/v%s/%s.tar.gz" % (homepage.rstrip("/"), version, prefix)
    )
    formula_text = render_formula(
        version=version,
        url=release_url,
        sha256=digest,
        homepage=homepage,
        has_vendored_wheels=wheelhouse_dir is not None,
        has_release_key=release_key_path is not None,
    )
    formula_path = output_dir / "maxcode.rb"
    formula_path.write_text(formula_text, encoding="utf-8")

    result: dict[str, Any] = {
        "package_path": str(tarball_path),
        "formula_path": str(formula_path),
        "platform": "darwin-arm64",
        "version": version,
        "runtime_format": RUNTIME_FORMAT,
        "package_sha256": digest,
        "file_count": len(entries),
    }
    if private_key_path is not None:
        manifest_path = output_dir / ("maxcode-%s-darwin-arm64.manifest.json" % version)
        signed = create_signed_manifest(
            tarball_path,
            release=version,
            platform="darwin-arm64",
            private_key_path=private_key_path,
            manifest_path=manifest_path,
        )
        result["manifest_path"] = signed["manifest_path"]
        result["signature_path"] = signed["signature_path"]
    return result


def _parse_args(argv: Optional[Sequence[str]] = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Build macOS Homebrew release bundle and formula.")
    parser.add_argument("--version", default=VERSION, help="Release version (default: %s)." % VERSION)
    parser.add_argument("--output-dir", type=Path, default=Path("dist"), help="Output directory (default: dist).")
    parser.add_argument("--url", default=None, help="Download URL written into the Homebrew formula.")
    parser.add_argument("--homepage", default=DEFAULT_HOMEPAGE, help="Project homepage URL.")
    parser.add_argument("--wheelhouse", type=Path, default=None, help="Optional directory of .whl files for offline install.")
    parser.add_argument("--release-key", type=Path, default=None, help="Optional public release.jwk to bundle.")
    parser.add_argument("--sign-key", type=Path, default=None, help="Optional private signing JWK to emit a signed manifest.")
    return parser.parse_args(argv)


def main(argv: Optional[Sequence[str]] = None) -> int:
    args = _parse_args(argv)
    result = build_homebrew_release(
        args.output_dir,
        version=args.version,
        url=args.url,
        homepage=args.homepage,
        release_key_path=args.release_key,
        private_key_path=args.sign_key,
        wheelhouse_dir=args.wheelhouse,
    )
    print(json.dumps(result, indent=2, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
