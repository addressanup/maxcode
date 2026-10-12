"""Native macOS evaluation tasks: manifest checks and opt-in reference grading."""

import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

from harness_runtime.sandbox import policy_for, wrap


ROOT = Path(__file__).resolve().parent.parent / "evals" / "macos-native" / "tasks"
OPT_IN = "MAXCODE_MAC_EVAL_ORACLE"
TASK_COUNT = 20
KEYS = {"schema_version", "id", "title", "category", "toolchain", "instruction", "timeout_seconds"}
CATEGORIES = ("logic", "build", "manifest", "concurrency")
TOOLCHAINS = ("swiftpm", "xcodebuild")
PASSED_ENVIRONMENT = ("HOME", "TMPDIR", "DEVELOPER_DIR")
_ID = re.compile(r"[a-z0-9]+(?:-[a-z0-9]+)*")
_SCHEME = re.compile(r"[A-Z][A-Za-z0-9]*")


class TaskError(ValueError):
    pass


def task_directories():
    return sorted(path for path in ROOT.iterdir() if path.is_dir())


def files(directory):
    if not directory.is_dir():
        return []
    return sorted(path.relative_to(directory).as_posix() for path in directory.rglob("*") if path.is_file())


def load(task_directory):
    """Validate one task directory and return its manifest."""
    try:
        manifest = json.loads((task_directory / "task.json").read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise TaskError("Unreadable task manifest: %s" % exc) from exc
    if type(manifest) is not dict:
        raise TaskError("Task manifest must be an object")
    expected = KEYS | ({"scheme"} if manifest.get("toolchain") == "xcodebuild" else set())
    if set(manifest) != expected:
        raise TaskError("Task manifest must contain exactly %s" % ", ".join(sorted(expected)))
    if manifest["schema_version"] != 1 or type(manifest["schema_version"]) is not int:
        raise TaskError("Unsupported task schema version")
    if type(manifest["id"]) is not str or _ID.fullmatch(manifest["id"]) is None or manifest["id"] != task_directory.name:
        raise TaskError("Task ID must be lowercase words joined by hyphens and match its directory")
    for key, limit in (("title", 80), ("instruction", 2000)):
        value = manifest[key]
        if type(value) is not str or not value.strip() or value != value.strip() or len(value) > limit:
            raise TaskError("Task %s must be trimmed nonempty text of at most %d characters" % (key, limit))
    if manifest["category"] not in CATEGORIES or manifest["toolchain"] not in TOOLCHAINS:
        raise TaskError("Unknown task category or toolchain")
    if "scheme" in manifest and (type(manifest["scheme"]) is not str or _SCHEME.fullmatch(manifest["scheme"]) is None):
        raise TaskError("Xcode scheme must be a simple type-style name")
    timeout = manifest["timeout_seconds"]
    if type(timeout) is not int or not 60 <= timeout <= 1800:
        raise TaskError("Task timeout must be an integer from 60 to 1800 seconds")
    repository, hidden, fixes = (files(task_directory / name) for name in ("repo", "checks", "solution"))
    if "Package.swift" not in repository:
        raise TaskError("Task repository must be a Swift package")
    if ".package(" in (task_directory / "repo" / "Package.swift").read_text(encoding="utf-8"):
        raise TaskError("Task packages must not fetch dependencies")
    for name in repository + hidden + fixes:
        if any(part.startswith(".") for part in name.split("/")):
            raise TaskError("Task files must not include hidden or build paths: " + name)
    if not hidden or any(not name.startswith("Tests/") or name in repository for name in hidden):
        raise TaskError("Hidden checks must add new files under Tests/")
    if not fixes or any(name in hidden for name in fixes):
        raise TaskError("A reference solution must change files without touching hidden checks")
    return manifest


def overlay(source, target):
    for name in files(source):
        destination = target / name
        destination.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(source / name, destination)


def check_command(manifest, package, scratch, *, private=None):
    """The fixed grading command; manifests never supply command text.

    With `private`, a writable folder, the command also suits maxcode's
    sandbox: macOS refuses SwiftPM's own nested sandbox, and shared caches move
    into the private folder.
    """
    if manifest["toolchain"] == "swiftpm":
        extra = [] if private is None else [
            "--disable-sandbox", "--manifest-cache", "local", "--cache-path", str(private / "swiftpm-cache"),
            "--config-path", str(private / "swiftpm-config"), "--security-path", str(private / "swiftpm-security")]
        return ["/usr/bin/swift", "test", *extra, "--package-path", str(package), "--scratch-path", str(scratch)]
    extra = [] if private is None else [
        "-IDEPackageSupportDisableManifestSandbox=YES", "-clonedSourcePackagesDirPath", str(private / "packages"),
        "-packageCachePath", str(private / "package-cache"), "-resultBundlePath", str(private / "result.xcresult")]
    return ["/usr/bin/xcodebuild", "-scheme", manifest["scheme"], "-destination", "platform=macOS",
            "-derivedDataPath", str(scratch), *extra, "test"]


def grade(task_directory, *, with_solution, with_checks=True, sandboxed=False):
    """Copy the task, add its hidden checks and run them. Returns (passed, log tail).

    `sandboxed` runs the check inside maxcode's sandbox, writable only in the
    package and a private folder.
    """
    if sys.platform != "darwin":
        raise TaskError("Native task grading requires macOS")
    manifest = load(task_directory)
    with tempfile.TemporaryDirectory(prefix="maxcode-mac-eval-") as temporary:
        package = Path(temporary) / "repo"
        shutil.copytree(task_directory / "repo", package)
        if with_solution:
            overlay(task_directory / "solution", package)
        if with_checks:
            overlay(task_directory / "checks", package)
        environment = {"PATH": "/usr/bin:/bin:/usr/sbin:/sbin", "LANG": "en_US.UTF-8", "TZ": "UTC"}
        environment.update((key, os.environ[key]) for key in PASSED_ENVIRONMENT if key in os.environ)
        command = check_command(manifest, package, Path(temporary) / "scratch")
        if sandboxed:
            private = Path(temporary) / "private"
            private.mkdir()
            command = check_command(manifest, package, private / "scratch", private=private)
            policy = policy_for([package], private, Path(temporary) / "no-state")
            command, environment = wrap(command, policy, environment)
        try:
            result = subprocess.run(command,
                                    cwd=str(package), env=environment, stdin=subprocess.DEVNULL,
                                    stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                                    timeout=manifest["timeout_seconds"], check=False)
        except subprocess.TimeoutExpired:
            return False, "timed out after %d seconds" % manifest["timeout_seconds"]
        return result.returncode == 0, result.stdout.decode("utf-8", "replace")[-4000:]
