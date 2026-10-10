# F5 diagnostic resource admission contract

Tier 2, solo assurance, based on `5297c79af9d78b099999b44fd85f40c0b2f3e913`.
All six foundation criteria remain complete. This is the first bounded F5
slice: mandatory resource requests fail closed at submission, and diagnostics
describe the runtime's actual enforcement. F5 remains incomplete.

## Scope and acceptance

Add `run --require-limits JSON` and the equivalent `TaskStore.submit`
keyword. Version 1 accepts positive integral `cpu_time_ms`, `memory_bytes`,
`disk_bytes`, and `processes` requirements. All are mandatory. The diagnostic
runtime has no backend enforcing these controls, so every nonempty request
raises `resource_limit_unavailable`. The CLI returns exit 8 before runtime-directory
creation, database open/migration, receipt lookup, task creation, Git work,
PTY probing or supervisor dispatch. Store calls reject before their submission
transaction. Invalid CLI requests return exit 2. An omitted
or empty request preserves the existing fixed-fixture behavior and fingerprints.

`doctor` adds a versioned resource-control report with each requested scope,
unit, unsupported result and reason. It retains `resource_limits=false`.
Host API availability, inherited restrictions, queue slots, output retention
and finite fixture duration cannot supply a positive enforcement claim.
The change selects no new platform, identity, service or isolation backend.
No persistent request containing a nonempty requirement is admitted; accepting
one later requires a separate persistence and native-enforcement implementation.

Tests must cover strict parsing, all four controls, both fixtures and dispatch
modes, fresh/current/legacy state, same-key retries, store calls, schema-valid
diagnostics, unchanged receipt/event/session bytes, and no launch after denial.
Run focused checks, then both full diagnostic platform suites, install/dependency
checks, lint/types and demo. Use private temporary state only.

## Mechanism boundary

CPU means cumulative execution-tree CPU time; memory means aggregate resident
memory; processes means concurrent processes including descendants. Disk means
aggregate run-owned workspace, scratch and output storage. Shared runtime
history/storage is outside that disk scope and needs its own retention policy.
These are requested limits, not measurements or enforced bounds.

Linux cgroup v2 provides scoped controllers, but its CPU bandwidth interface
is a rate over a period, memory can transiently exceed `memory.max`, and the
PID controller counts kernel tasks, including threads. These distinctions
must be resolved and tested before mapping a request to an effective backend.
[Kernel cgroup v2 documentation](https://docs.kernel.org/admin-guide/cgroup-v2.html).
Python's resource interfaces expose OS-dependent per-process limits; importing
the module is insufficient evidence for an execution-tree guarantee.
[Python resource documentation](https://docs.python.org/3.11/library/resource.html).
Apple's archived manual describes `RLIMIT_NPROC` as user-wide and RSS as memory
pressure preference. It supplies no current native Mac enforcement proof.
[Apple setrlimit manual](https://developer.apple.com/library/archive/documentation/System/Conceptual/ManPages_iPhoneOS/man2/setrlimit.2.html).
Our decision is to keep all four controls unavailable until a native backend
proves the declared semantics, including launch, descendant and owner-loss
boundaries. Installed service/logout behavior and release targets remain F5 work.

## Compatibility, risks and rollback

Canonical/runtime formats remain 2/8; no dependencies or existing records
change. The new doctor field is optional in the version-1 response schema so
earlier responses remain valid; when present its contract is strict. Clients
validating against an older packaged schema must update to read the new field.
Unknown names, duplicate JSON keys/options, nonintegral values, null, booleans,
nonfinite values and excessive input fail explicitly. Errors list known control
names without echoing request values or unknown keys.

The CLI checks before opening state; callers constructing a writable TaskStore
have already opened its database, but submit must reject before any transaction
or receipt lookup. Denial takes precedence over old idempotent success, so a
retry cannot silently return an earlier unrestricted receipt. Removing a
requirement is a separate caller decision; this slice never does so itself.

Rollback restores the prior code and schema. No database restoration is needed
because this slice adds no admitted/persisted resource-policy state. Older
binaries reject the new CLI flag. This negative admission contract cannot
enforce policies against a caller intentionally using older code or omitting
requirements; the existing diagnostic profile trusts its OS user.

## Verification and self-review

10 October 2026, against candidate `4bb728d5566e015aa0635f8e749ce3ca2b624e17`:
all 66 tested source/test/schema/config hashes also match its Git blobs.

| Check | Result |
|---|---|
| New focused suite, native Mac | All 13 pass in 2.372 seconds. |
| New focused suite, installed Linux wheel | All 13 pass in 2.909 seconds. |
| Full native suite | 396 total: 352 pass and 44 Linux-only cases skip in 324.339 seconds. |
| Initial full Linux suite | 396 tests in 508.320 seconds; four failures and one teardown error across three existing scope tests. All 13 new admission cases pass. |
| Unchanged Linux recheck | All three affected methods, including subcases, pass in 14.902 seconds. |
| Final full Linux rerun | All 396 pass in 276.720 seconds. |
| Constrained editable/wheel installation and dependency checks | Pass on both profiles. |
| Ruff and mypy | Pass on both profiles; 25 source/demo modules. |
| Persistence demo | Pass on both profiles. |
| Compatibility | Python 3.9 syntax passes for all 58 Python files; packaged JSON Schemas validate. All 73 numbered requirements and 29 release-test definitions remain unchanged. |
| Documentation | All 37 Markdown files, 358 local links/anchors, code fences and diff whitespace pass. |

Native evidence uses macOS 27.0.1 / Darwin 27.0.0 arm64, CPython 3.11.15,
SQLite 3.53.1 and system Git 2.54.0 (Apple Git-157). Linux uses the unchanged
digest-pinned Debian Bookworm test base on Linux 7.0.12-linuxkit aarch64,
CPython 3.11.17, SQLite 3.40.1, Git 2.39.5, UID 10001 and `--init`.
Temporary databases are local to each environment. The full platform suites
run sequentially; no existing test deadline or assertion changes.

The initial Linux failures were in `test_linux_scope.LinuxScopeTests`:
`test_command_deadline_stops_at_root_reap_for_fixture_and_git` reported `failed`
instead of `finished` for its 0.3-second `deadline` scenario;
`test_deep_chain_has_full_drain_then_recorded_emergency_cleanup` observed two
unreaped children in the natural case and 12 live members in the cancel case;
`test_installed_cli_scope_contract_and_repeated_git_preparation` returned the
existing 10-second client timeout instead of fixture completion, then its
temporary-directory teardown reported directory not empty. These observations
do not establish a root cause. The three-method recheck and final full rerun
pass without source, test, deadline or assertion changes. A passing rerun does
not establish timing reliability under every load or extend scope guarantees.

The tested image `maxcode-resource-admission-tests:local` has image ID
`sha256:31e58fe31d01861179481aa4dc32b4175ca1fddfae7758660c4d8a29833a9407`.
Its runtime wheel SHA256 is
`a7165ee77ce37ec8179bc041757be7cb0ae372d60161819005608498b49f9f7f`.
All 66 source/test/schema/config files match the image byte-for-byte, and
all 28 installed package Python/schema files match its source.

Solo self-review covers the parser, CLI and store effect ordering, retry
semantics, historical formats, capability/schema truthfulness, and rollback.
Tests confirm exact database bytes survive denied CLI requests at formats 7,
8 and an unknown future version; rejected store calls never enter a transaction.
Existing canonical session/event/receipt history remains consistent. Duplicate
keys and options cannot silently replace a mandatory request with an empty one.
The new schema preserves old doctor responses while rejecting positive or
malformed control reports. No production process-control, queue-claim,
supervisor, migration, dependency or host-enforcement mechanism changes.

This is self-review, not an independent audit. No installed service, release,
publication, privileged host configuration or model execution is authorized by
this slice. Positive native enforcement, service/session lifecycle, release
targets and the rest of F5 remain unqualified.
