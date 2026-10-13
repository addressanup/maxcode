"""Native Xcode diagnostic driver (macOS only): the owned toolchain check.

Tool paths arrive as explicit arguments — the driver never sniffs PATH, so a
run uses exactly the toolchain the probe reported. Stdlib only: the fixture is
spawned under `python -I` without site paths (same constraint as fixture.py).
"""

import argparse
import os
import shutil
import subprocess
import sys
import tempfile

XCODEBUILD = "/usr/bin/xcodebuild"
XCODE_SELECT = "/usr/bin/xcode-select"
SWIFTC = "/usr/bin/swiftc"
PROBE_TIMEOUT = 60
BUILD_TIMEOUT = 300

PROGRAM = ('import Foundation\n'
           'print("xcode-check \\(ProcessInfo.processInfo.systemUptime > 0)")\n')


def _tool(path, *args, timeout):
    try:
        result = subprocess.run([path, *args], stdin=subprocess.DEVNULL,
                                stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                                timeout=timeout, check=False, text=True)
    except (OSError, subprocess.TimeoutExpired):
        return None, None
    return result.returncode, (result.stdout or "").strip()


def run_check(xcodebuild=XCODEBUILD, xcode_select=XCODE_SELECT, swiftc=SWIFTC):
    """Run the check and return (evidence lines, ok)."""
    lines, ok = [], True

    def step(name, path, *args, timeout=PROBE_TIMEOUT):
        nonlocal ok
        code, out = _tool(path, *args, timeout=timeout)
        if code is None:
            lines.append("%s: error tool_failed" % name)
            ok = False
            return None
        first = out.splitlines()[0] if out else ""
        lines.append("%s: %s" % (name, first or ("exit %d" % code)))
        if code != 0:
            ok = False
            return None
        return out

    step("xcodebuild_version", xcodebuild, "-version")
    step("xcode_select", xcode_select, "-p")
    step("swiftc_version", swiftc, "--version")
    if not ok:
        return lines, False

    workdir = tempfile.mkdtemp(prefix="maxcode-xcode-check-")
    try:
        source = os.path.join(workdir, "check.swift")
        binary = os.path.join(workdir, "check")
        with open(source, "w", encoding="utf-8") as handle:
            handle.write(PROGRAM)
        if step("compile", swiftc, "-o", binary, source,
                timeout=BUILD_TIMEOUT) is not None:
            step("run", binary)
    finally:
        shutil.rmtree(workdir, ignore_errors=True)
    return lines, ok


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--xcodebuild", default=XCODEBUILD)
    parser.add_argument("--xcode-select", default=XCODE_SELECT)
    parser.add_argument("--swiftc", default=SWIFTC)
    args = parser.parse_args()
    lines, ok = run_check(args.xcodebuild, args.xcode_select, args.swiftc)
    for line in lines:
        os.write(1, (line + "\n").encode("utf-8"))
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
