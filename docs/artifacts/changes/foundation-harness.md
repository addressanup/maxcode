# Foundation harness completion

Tier 2, solo assurance. The six-step foundation assessment found an existing
product specification, selected stack and test suite, but no repeatable lint/type
checks or complete install resolution. Complete that development harness before
the held fixed-counter broker build. The foundation documents reference existing
decisions and supplement missing evidence; they do not change product scope.

Acceptance: exact runtime dependency constraints preserve the existing Python
compatibility boundary; package installation and dependency checks pass; Ruff
correctness checks and incremental mypy checks cover source; unit/integration
tests and persistence demo pass; CI runs the same commands on Linux/macOS.
Document environment configuration, logging, actual test environment and
qualification limits. Add no product feature during this step.

Risks: dependency resolution can vary by interpreter; static checks can expose
pre-existing typing/import issues. Use explicit Python markers and narrow
behavior-preserving fixes, and retain the full test suite. Do not claim strict
typing, hosted CI success, or platform qualification from local checks.

Rollback: revert this harness change and foundation supplements; no database,
CLI contract, running service or schema migration changes. Review the final diff
for unintended runtime effects. Verification is recorded in the foundation
harness document and local command results; review is self-review.
