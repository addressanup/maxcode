# Dual-platform greenfield scope

Tier 2, solo assurance. The user requested continued greenfield iteration and
selected **both Linux and macOS** for the first usable version on 8 October 2026,
then required native Mac tools, including Xcode, with no required Docker/Linux VM.
The earlier specification assumed one Linux runtime platform; that would not
satisfy the selected product scope.

## Scope and acceptance

- The first-release journey, external adapter, distribution, and applicable
  acceptance tests require evidence on Linux and macOS under declared profiles.
- The current specification retains all 73 requirement IDs and 29 release-test
  definitions. Different platform mechanisms cannot waive required behavior.
- The existing specification records product framing, success measures,
  greenfield coverage, decisions, risks, and an ordered Foundation backlog.
- The architecture records a shared Python/SQLite core and native platform
  broker boundaries, including ownership, uncertainty, and service constraints.
  Supported versions/architectures, enforcing mechanisms, identity, and service
  integration must be selected and verified before their affected builds.
- macOS qualification includes a controlled native Xcode build/check. A Linux
  guest alone cannot satisfy the Mac support requirement.
- README distinguishes the selected targets from implemented diagnostic support;
  the revision-0.5 review is marked historical.

This change edits planning documents only. It creates no execution backend,
installs no service, changes no database or runtime permissions, and makes no
claim that Foundation or a release gate is complete. Greenfield planning covers
the next fixed-counter broker build; native enforcement feasibility remains due
before general tool/agent execution.

## Risks, verification, and rollback

Linux descendant-cleanup evidence does not prove the macOS lifecycle. A required
VM/container dependency conflicts with the user's native Mac decision.
Supporting both platforms expands qualification and packaging work; missing
enforcement cannot silently weaken the contract.

Check local links/anchors, requirement-to-test coverage, platform-scope
consistency, and the final documentation diff. Review is self-review. Runtime
tests need not be repeated for this documentation-only change; existing test
results remain historical evidence. Rollback restores these document edits and
requires no data migration; it does not change the user's recorded platform
preference.
