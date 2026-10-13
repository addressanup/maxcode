"""Native Xcode diagnostic probe (AT-13): toolchain discovery for admission.

`capability` proves a real Xcode toolchain runs on this macOS host — no Docker
or VM dependency — and reports the exact tool paths and versions a fixture run
will use. The owned child that executes the check is `xcode_fixture.py`, kept
stdlib-only because it is spawned under `python -I` without site paths.
"""

import os
import platform
import subprocess
import sys

from harness_state import StateError

from .xcode_fixture import (PROBE_TIMEOUT, SWIFTC, XCODE_SELECT, XCODEBUILD)


class XcodeUnavailable(StateError):
    code = "xcode_unavailable"


def _tool(path, *args, timeout, run=subprocess.run):
    try:
        result = run([path, *args], stdin=subprocess.DEVNULL,
                     stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                     timeout=timeout, check=False, text=True)
    except (OSError, subprocess.TimeoutExpired):
        return None, None
    return result.returncode, (result.stdout or "").strip()


def capability(*, run=subprocess.run):
    """Whether this host can run a real Xcode toolchain check, proven live."""
    report = {"schema_version": 1, "available": False,
              "platform": platform.system(), "xcodebuild": None,
              "xcode_version": None, "xcode_select": None, "swiftc": None,
              "swift_version": None, "reason_code": None}
    if sys.platform != "darwin":
        report["reason_code"] = "xcode_platform_unsupported"
        return report
    if not (os.path.isfile(XCODEBUILD) and os.access(XCODEBUILD, os.X_OK)):
        report["reason_code"] = "xcodebuild_unavailable"
        return report
    code, out = _tool(XCODEBUILD, "-version", timeout=PROBE_TIMEOUT, run=run)
    if code != 0 or not out or not out.startswith("Xcode "):
        report["reason_code"] = "xcodebuild_error"
        return report
    report.update(xcodebuild=XCODEBUILD, xcode_version=out.splitlines()[0],
                  xcode_select=XCODE_SELECT)
    if not (os.path.isfile(SWIFTC) and os.access(SWIFTC, os.X_OK)):
        report["reason_code"] = "swiftc_unavailable"
        return report
    code, out = _tool(SWIFTC, "--version", timeout=PROBE_TIMEOUT, run=run)
    if code != 0 or not out:
        report["reason_code"] = "swiftc_error"
        return report
    report.update(swiftc=SWIFTC, swift_version=out.splitlines()[0],
                  available=True)
    return report


def require_available(*, run=subprocess.run):
    report = capability(run=run)
    if not report["available"]:
        raise XcodeUnavailable("No working Xcode toolchain on this host: %s"
                               % report["reason_code"])
    return report
