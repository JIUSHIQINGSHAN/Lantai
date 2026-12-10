# Support parent ownership diagnosis

Date: 2026-12-11 (Asia/Shanghai).
Base: `a6fb9cca2490e2bc2ad91eb53ee55a25e1ab2f51`.
Contract: [ADR-0109](../adr/0109-source-deletion-disposal.md).

## Reproduction and cause

A same-owner derived memory B names root A as its source. A same-owner
candidate or chunk C also supports B, but C's document_id points to D owned
by another user, tenant or agent, or to an ownerless parent. Normalization
replaced C with D after checking C's scope alone. Witness filtering discarded
D, while the unknown-source check saw an existing row and lost uncertainty.
Preview therefore classified B as unsupported, enabling physical deletion.
An archived or retired MemoryItem at the referenced parent ID had the same
failure. RawDocument itself has no lifecycle status; these cases represent
malformed parent references, not inactive RawDocument rows.

Real synthetic SQLite tests call public preview_deletion and apply_deletion.
The initial red run recorded 12 failures and 14 passes before product changes.
Missing parents already required review and served as a conservative control.

## Minimal correction

Canonicalize a candidate/chunk ID only when its parent is an actual
RawDocument with the derived memory's user, tenant and agent scope. Otherwise
retain the unresolved child ID so uncertainty requires review, preserving the
existing ADR contract. Candidate origins still participate in dependency
tracking. Relevant parent IDs also participate in the confirmation snapshot,
including unsafe parents, so changed content, scope or newly appearing parents
invalidate previous confirmation. No stored ownership or source data is repaired.

## Verification

Interpreter: the task's frozen Python 3.14.7 environment. Its machine-specific
path is recorded only in the ignored execution logs.
Runner: the closeout worktree's isolated run_checks.py with this worktree
selected via --project and a fresh synthetic data directory.
Target: `tests/test_deletion_support_source_normalization.py` only.
Final result: 40 passed in 18.59 seconds; targeted Ruff lint and formatting
checks and git diff --check passed.

Coverage includes candidate and chunk support, foreign user/tenant/agent,
ownerless and missing parents, live/archived/retired MemoryItem aliases,
parent content/ownership changes and missing-parent appearance invalidating
confirmation. Existing trusted-independent-source and real extraction paths
remain green. Raw red/green logs are in the closeout task evidence directory
as support-owner-red.txt and support-owner-green.txt.

These results cover synthetic local storage only. No production data, settings,
model calls, network publishing, or release actions were used. Full-suite
validation remains part of the integrating worktree's closeout gates.
