# Technology selection

Keep the implemented stack for the diagnostic runtime. This assessment supplies
the missing comparison for the recorded decision; it does not change the
product architecture or select future provider/isolation/service mechanisms.

Scores are project-specific judgments (1 poor, 5 strong), equally weighted;
they are not measured language performance or ecosystem rankings.

| Runtime candidate | Reuse current state/tests | Native OS boundary fit | Schema/transaction implementation effort | Small local install | Total / 20 |
|---|---:|---:|---:|---:|---:|
| Python + standard library + jsonschema | 5 | 4 | 5 | 3 | 17 |
| Rewrite shared core in Go | 1 | 4 | 3 | 5 | 13 |
| Rewrite shared core in Rust | 1 | 5 | 3 | 5 | 14 |

Python is selected because changing language would replace verified state and
process code without resolving the unbuilt native enforcement decisions.
Native helper implementations remain possible behind the selected broker
boundary if later feasibility work requires them.

| Durable-store candidate | Local operation | Atomic state/event/receipt writes | Existing implementation | Operational simplicity | Total / 20 |
|---|---:|---:|---:|---:|---:|
| SQLite WAL through Python sqlite3 | 5 | 5 | 5 | 5 | 20 |
| Separate local database server | 3 | 5 | 1 | 2 | 11 |
| JSON files plus custom journal | 5 | 2 | 1 | 3 | 11 |

SQLite retains the already tested transaction boundary. It does not by itself
establish host power-loss durability or safe backups; keep the
[storage limits](../../README.md#storage-and-recovery-limits).

| Area | Selected technology and compatibility |
|---|---|
| Runtime | CPython, package syntax floor 3.9, maintained 3.11+ preferred. The local verification environment is 3.11.15; CI currently uses 3.11. Python 3.9 compatibility is not a recommendation to deploy an unmaintained interpreter. |
| Database | Python's bundled SQLite; WAL, `BEGIN IMMEDIATE`, `synchronous=FULL`. Record the actual SQLite version with test evidence; it is interpreter-supplied, not a pip dependency. |
| Schema | Draft 2020-12 via `jsonschema==4.25.1`, plus existing semantic validation. Packaged schema files remain the single source. |
| Repository operations | System Git >=2.31; record the actual version. Keep unsupported-repository limits in the [workspace contract](../git-workspaces.md#execution-boundary-and-supported-repositories). No new Git library. |
| Process/OS boundary | Existing Python subprocess, selectors, POSIX locks and native Linux primitives. Linux and macOS; no Windows runtime claim. [F3 diagnostic PTYs](../artifacts/changes/pty-platform-contract.md) select `openpty` plus a fresh isolated `Popen` helper, retaining foreground dispatch. The [durable terminal slice](../artifacts/changes/durable-pty.md) implements that mechanism with bounded input and replay; general execution and installed services retain their scheduled decisions. |
| Packaging | Setuptools 79.0.1; exact build pin. Existing package/console entry point retained. |
| Tests | Standard-library unittest and real temporary databases/processes; existing Docker image by digest and Linux/macOS CI. |
| Static checks | Development-only Ruff 0.11.13 and mypy 1.15.0, pinned to versions that retain the Python 3.9 analysis target. Start with correctness lint and checking untyped bodies; do not claim strict typing. |

The full runtime dependency resolution is pinned in
[`constraints.txt`](../../constraints.txt), including indirect dependencies.
The established 3.11 environment uses attrs 26.1.0, jsonschema-specifications
2025.9.1, referencing 0.37.0, rpds-py 2026.9.1 and typing_extensions 4.16.0.
Python markers retain referencing 0.36.2 for Python 3.9 and rpds-py 0.27.1 for
Python 3.9/3.10, matching their declared Python compatibility
([referencing metadata](https://pypi.org/project/referencing/0.36.2/),
[rpds-py metadata](https://pypi.org/project/rpds-py/0.27.1/)). Resolution pins are
not evidence that every interpreter/platform combination has been tested.

Install with the constraints file locally, in CI, and in the test image. The
package's direct dependency stays exact in `pyproject.toml`; distributing a
standalone unconstrained install does not freeze indirect dependencies. Release
packaging must consume the pins and qualify its selected interpreter/OS/CPU.
Updating pins requires install and verification again. Native wheels or required
build toolchains must exist for the eventual package targets.

Ruff reads the project configuration from `pyproject.toml`
([configuration reference](https://docs.astral.sh/ruff/configuration/)); mypy
checks function bodies incrementally with `check_untyped_defs`
([configuration reference](https://mypy.readthedocs.io/en/stable/config_file.html)).
These tools add development checks; they do not add production dependencies.
