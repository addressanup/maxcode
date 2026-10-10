# F5 native resource-limit feasibility

Tier 2, solo assurance, based on `c68f8957f9a7f27971c42b15f594d78c18d9dcd7`.
The six foundation steps remain complete. This bounded slice adds repeatable
native probes before choosing a positive resource-enforcement backend. It keeps
the [mandatory request contract](resource-admission-contract.md) unchanged.

## Scope and acceptance

Test inherited POSIX resource limits in fresh, finite helper processes on the
existing native macOS and Linux diagnostic profiles. Establish both actual
per-process enforcement and the mismatch with whole-run requirements:

- CPU: measure default soft-signal termination, then native behavior when that
  signal is ignored. Three individually compliant descendants can collectively
  exceed the inherited CPU allowance.
- Memory: distinguish the Mac RSS/address-space alias and rejected request from
  accepted Linux RSS limits that permit new resident-memory growth.
- Disk: `RLIMIT_FSIZE` rejects an oversized file but permits multiple files
  whose allocated storage exceeds that same allowance.
- Processes: a small `RLIMIT_NPROC` can deny a first child because processes
  outside the execution tree share its real user ID.

All limits apply only inside fresh helpers. Use retained `Popen` handles,
bounded CPU/allocation/file workloads, finite deadlines and temporary storage.
Do not install jobs, change host limits, alter identities, fill disks or depend
on exhausting host memory/process capacity. Observe cgroup availability without
writing its hierarchy. No runtime code, formats, dependencies, CLI admission or
effective capability changes belong to this slice. Future native backends need
their own launch, descendant, authority, owner-loss and native-tool evidence.

Acceptance: probes pass on both recorded diagnostic environments; positive and
negative controls are distinguishable; caller limits remain identical; relevant
admission tests, lint/type checks and source compatibility pass. Review the final
diff and record actual results, including failures and skipped coverage.

## Findings and next boundary

The six [platform tests](../../../tests/test_resource_platform.py) use the fixed
[helper](../../../tests/resource_limit_worker.py), never runtime tool dispatch.
They establish the following observations on the existing diagnostic profiles:

| Probe | Native Mac | Linux test container | Consequence for the mandatory request |
|---|---|---|---|
| CPU, soft/hard limits 1/2 seconds | Default `SIGXCPU` terminates the helper. Ignoring it permits 3 CPU seconds and normal exit while the limit pair still reads 1/2. | Default `SIGXCPU` terminates the helper; ignoring it reaches `SIGKILL`. | A set/get round trip does not prove the same enforcement on both platforms. The Mac observation is bounded to this workload. |
| CPU, inherited 2-second limit | Three sequential children each consume at least 0.8 CPU seconds and finish. | Same. | Collected child CPU usage exceeds 2 seconds while each child stays below 2. The inherited limit is not a cumulative run budget. |
| Resident memory | `RLIMIT_RSS == RLIMIT_AS`; requesting a value 8 MiB above peak RSS raises `ValueError` and leaves the limit unchanged. | Setting RSS to current residency plus 8 MiB succeeds; touching a retained 32 MiB buffer grows measured residency above that limit. | Neither observation supplies the requested aggregate resident-memory control. Rejection of this Mac value does not prove all address-space limits unavailable. |
| File size, 32 KiB | Two complete files occupy more than 32 KiB in aggregate; appending past one file's limit fails with `EFBIG`. | Same. | A file-size ceiling is not a run-storage quota. |
| Process count, 2 | An unrestricted child succeeds. After lowering the helper's limit, its first child is denied with `EAGAIN`, even though a two-process tree would fit. | Same, as UID 10001. | Processes outside the helper's tree share the real UID; this is not independent per-run capacity. |

These observations rule out mapping the four requests directly to inherited
`setrlimit` values. They do not rule out other native backends. CPU measurements
use CPU clocks and reaped-child usage; RSS high-water marks are explicitly
separate from current residency. Linux uses `/proc/self/smaps_rollup` before and
after allocation, since the faster `statm` report can be inaccurate.
[Linux memory-accounting manual](https://man7.org/linux/man-pages/man5/proc_pid_statm.5.html).
The high-water mark is not current RSS and usage metrics survive `exec`.
[Linux getrusage manual](https://man7.org/linux/man-pages/man2/getrusage.2.html).
These measurements are feasibility evidence, not a production accounting loop.
The tests deliberately fail if a later OS changes these observations; updating
them requires new evidence and never automatically enables runtime admission.

Run just the six probes with
`python -m unittest discover -s tests -p test_resource_platform.py -v`, or include
the 13 existing admission tests with `-p 'test_resource*.py'`. The normal suite
and unchanged CI discovery include all six automatically.

The local Mac SDK header confirms the RSS/AS alias. Apple's published XNU
[resource definitions](https://github.com/apple-oss-distributions/xnu/blob/main/bsd/sys/resource.h)
and [limit setter](https://github.com/apple-oss-distributions/xnu/blob/main/bsd/kern/kern_resource.c)
also distinguish address-space validation from CPU timing. Published source is
supporting context, not proof of the exact running kernel. The archived Mac
manual's RSS wording alone was insufficient for this profile. Python documents
OS-dependent resource APIs, and Linux documents per-process CPU/file limits,
user-wide process counting and the historical RSS behavior.
[Python resource documentation](https://docs.python.org/3.11/library/resource.html),
[Linux getrlimit manual](https://man7.org/linux/man-pages/man2/getrlimit.2.html).

A read-only Linux inspection finds cgroup v2 controllers `cpuset cpu io memory
hugetlb pids rdma`, but the container's cgroup mount is read-only, its
`cgroup.subtree_control` is empty, UID 10001 lacks directory write access, and
`/run/systemd/system` is absent. Controller names do not provide delegated
authority. This environment supplies no positive cgroup or installed-systemd
qualification. No remount, delegation, privileged container or manager job was
created. The next Linux feasibility step needs an isolated environment with an
explicitly delegated hierarchy. CPU rate, memory charge and kernel-task limits
must retain their actual semantics when compared with the request contract.
[Kernel cgroup v2 documentation](https://docs.kernel.org/admin-guide/cgroup-v2.html).

For macOS, evaluate a native broker/identity/storage boundary that supports
native developer tools before admitting limited work. Service manager ownership
and logout behavior remain a separate F5 decision: simply wrapping the existing
detached launcher in a job has not been qualified. No first-release OS/CPU range,
enforcement backend, identity mechanism or installed-service behavior is selected
here. All four runtime capabilities remain false and nonempty mandatory requests
continue to reject before admission.

## Verification and self-review

10 October 2026, against candidate `791305cdff33e87b4d9b1d0edf6d08ea4a724f27`.
All 68 tested source/test/schema/config hashes match its Git blobs.
Native evidence uses macOS 27.0.1, build 26A434 / Darwin 27.0.0 arm64, CPython
3.11.15, SQLite 3.53.1, system Git 2.54.0 (Apple Git-157), UID 501. Linux uses
the existing digest-pinned Debian Bookworm test base on Linux 7.0.12-linuxkit
aarch64, CPython 3.11.17, SQLite 3.40.1 and UID 10001 with `--init`.
Each environment uses its own temporary files and databases. The full suites
run sequentially; no existing assertion or deadline changes.

| Check | Result |
|---|---|
| Six native probes plus 13 existing resource-admission tests | All 19 pass on Mac in 9.167 seconds and Linux in 9.054 seconds. The Mac full run also includes the final Linux-only `smaps_rollup` helper change. |
| Full native Mac suite | 402 total: 358 pass and 44 Linux-only tests skip in 318.258 seconds. |
| Initial full Linux suite | 402 tests in 342.422 seconds; two assertion failures in subcases of one existing Git descendant-cleanup method. All 19 resource tests pass. |
| Unchanged Linux recheck | The affected method, including all three subcases, passes in 6.593 seconds. |
| Final full Linux rerun | All 402 pass in 293.139 seconds with the same image, source and deadlines. |
| Dependency checks, Ruff and mypy | Pass on both profiles; mypy checks 25 source/demo modules. Dependencies, installation configuration and runtime code are unchanged. |
| Persistence demo | Pass on both profiles. |
| Compatibility | All 60 Python files parse as Python 3.9; packaged JSON Schemas validate; 73 numbered requirements and 29 release-test definitions are unchanged. |
| Documentation | All 38 Markdown files and 369 local links/anchors, code fences and diff whitespace pass. |

The tested image `maxcode-native-resource-tests:local` has image ID
`sha256:acd0ddde667b3c3d29ea38145c5ef4f27d22f38260185c0a0746babccfc8e85c`.
All 68 source/test/schema/config files match its source byte-for-byte, and all
28 installed package Python/schema files match that source. Only two new test
files and documentation differ from the baseline; existing runtime/test code,
schemas, formats 2/8, dependency pins, image definition and CI are unchanged.

Initial probes deliberately tested assumptions and
exposed two Mac mismatches: expected hard CPU termination did not occur, and the
small RSS request was rejected. The revised tests record those distinct results
and add a default CPU-signal positive control. An initial Linux assertion also
incorrectly used growth from a historical RSS high-water mark as current growth;
it observed 45,645,824 bytes against a 49,180,672-byte assertion. Current residency
is now measured with `smaps_rollup`; the assertion directly checks that the new
resident bytes exceed the installed limit. No runtime assertion or deadline was
changed to accommodate these findings.

The initial full Linux run failed
`test_linux_git_unconfirmed_cleanup_preserves_scope_failure`: the `natural`
subcase observed zero live members instead of one; the `cancel` subcase observed
an exited resource instead of unknown. The `shutdown` subcase passed. The fixed
fixture gives these descendants a two-second lifetime, so the expected live
observation has a time boundary. That is consistent with the failures but does
not establish their exact cause; the failed run retained no child exit-time
trace. The unchanged isolated recheck passes. This method executes before the
new resource probes; no runtime, existing fixture, test assertion or deadline
was changed. Preserve these observations alongside the final rerun; a passing
rerun does not establish timing reliability under every load.

Rollback removes the test fixtures and documentation; runtime state requires no
migration or restoration. The fixed helpers lower only their own limits, refuse
to relax inherited limits, set their core-size limit to zero and have wall-clock backstops.
Child owners retain real `Popen` handles through cleanup. The runner checks that
all five of its own limit pairs remain identical after each test. The process
probe explicitly skips root; the recorded profiles run it as non-root. This is
solo self-review, not an independent audit or completed F5 qualification.
