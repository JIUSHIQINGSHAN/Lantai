# Deletion residue diagnosis, 2026-12-11

Scope: accepted PR #106 P0, evaluated against
`ec3846acc109764224ff81a84c713d6dc6225c63` in a detached, synthetic-only worktree.
This records storage behavior, not inspection or cleanup of a personal database.

## Reproduction and root cause

The confirmation service already removed source-bound evidence and invalidated
related proposals. It did not discover `MemoryUsageFeedback` or `ConflictEvent`.
Their `memory_id` fields are exact parent references, but SQLite does not enforce
a cascade for them. After a successful confirmed deletion, the real SQLite scan
found one feedback `query` row or one conflict `incoming_ref` and `detail` row.

The separate internal `promoter.delete_memory` path removed facts, edges, the
memory and FTS, but omitted evidence, feedback, conflicts, proposals and
checkpoints. Five minimal real SQLite/FTS cases each reproduced the corresponding
content residue after an `ok: True` receipt.

A second exact relationship matters for applied `add` proposals. Their
`target_memory_id` is empty; the memory's checkpoint identifies the originating
proposal through `proposal_id`. Both deletion paths left that proposal's patch
and reason behind. Two additional real tests reproduced this omission.

The internal path also propagated a vector-store error after its SQL commit.
Its caller could receive an exception even though the memory had been deleted.
This was reproduced separately, with the failing external storage boundary
checking that SQL and the audit had already committed before raising.

## Fix and safety boundary

- A read-only scanner reports marker, table, column and affected row count. It
  checks persisted SQLite text/JSON columns, nested JSON values and FTS text
  columns, including Unicode JSON escapes. It does not output scanned payloads,
  select records for deletion, or change database settings.
- A small shared storage helper collects copies only through exact memory,
  evidence and checkpoint/proposal identifiers. Both deletion paths use the same
  proposal invalidation rule. It does not follow derived-memory relationships or
  search for matching text.
- The confirmation preview includes feedback/conflict artifacts and the actual
  relevant checkpoint state in its fingerprint. Inserts and updates after the
  preview invalidate the old confirmation. Existing identity, explicit-confirm
  and independent-source rules remain in force.
- Feedback and conflict tables lack independent owner columns. Their exact
  `memory_id` inherits the already-authorized parent memory's scope. Evidence and
  proposals have independent owner fields: an unknown or mismatched owner blocks
  the whole operation. The internal compatibility path preserves the existing
  ability to delete an ownerless memory without independent copies; it does not
  silently claim ownerless evidence or proposals.
- Internal deletion holds the SQLite write lock while collecting and disposing
  direct copies. Facts, copies, checkpoints, both edge endpoints, the memory,
  FTS and a hash/length audit share one transaction. Real SQL-trigger failures
  prove rollback of the entire operation.
- Pending/approved related proposals are rejected; applied terminal proposals
  retain their status. Patch, reason and provenance are cleared and the decision
  reason becomes an identifier-only deletion receipt. Audit rows retain no
  source text.
- Vectors are removed after SQL commit. A vector failure returns
  `vector_cleanup_pending` and a warning, without claiming that committed SQL
  work rolled back.

## Evidence

The frozen interpreter uses Python 3.14.7 with the repository's locked
development dependencies, including Chroma 1.5.9. Its machine-specific path is
recorded only in the ignored execution logs.
All pytest commands ran through the root task's isolated settings wrapper, with
fake credentials, a task-specific ASCII temporary directory and no model calls.
Logs record the command, project, interpreter, temporary directory and HEAD;
logs before the fix commit also cover the stated uncommitted test/code changes.

Evidence under `.scratch/suggestions-closeout/evidence/` in the integration
worktree:

| Log | Observed result |
| --- | --- |
| `residue-scanner-red.txt` | Scanner absent; expected collection failure |
| `residue-scanner-green.txt` | 7 real scanner tests passed |
| `residue-copies-red.txt` | 2 exact confirmed-deletion residue failures |
| `residue-copies-green.txt` | Those 2 cases passed after copy discovery |
| `residue-internal-red.txt` | 5 exact internal-deletion residue failures |
| `residue-origin-red.txt` | 2 checkpoint-origin proposal residue failures |
| `residue-vector-failure-red.txt` | Internal postcommit vector exception reproduced |
| `residue-focused-green.txt` | 36 scanner/deletion tests passed |

The vector red run also reported a nested test-fixture teardown problem. The
test's vector getter override was moved into a local monkeypatch context; the
clean focused run above reports no module-state residue.

## Limits

Single-memory deletion keeps independent original documents and candidates;
their presence is expected retention, not permission to delete by text match.
The existing session-purge contract keeps committed formal memories. Standalone
retract still retains the memory and its feedback/conflict rows, while disabling
retrieval. These are distinct from physical deletion.

The scanner is an offline diagnostic for caller-supplied synthetic databases. It
does not prove secure erasure of SQLite free pages, binary fields, backups,
external host conversations, unlinked historical copies or model behavior.
The scenario runner and control-operation matrix are separate integration work;
this report does not claim their acceptance before their own recorded checks.

## Internal success receipt compatibility

The integrated deletion family recorded 266 passes and three failures. All three
stopped at existing exact assertions on the internal success receipt: the new
cleanup fields were emitted even when vector deletion succeeded. A separate
three-test replay reproduced this failure without changing those assertions.

Normal internal success keeps the established `{"ok": true}` receipt. Only an
actual postcommit vector failure adds the pending identifiers and warning. This
preserves failure visibility without changing the normal success contract. The
confirmed source-deletion receipt remains governed by its separate contract.

Independent review also identified two failure-boundary gaps. The new write lock
was acquired before the internal exception-to-receipt handler, and the maintained
internal document cascade discarded pending cleanup fields returned by each
memory deletion. A real second SQLite writer reproduced the lock exception;
two actual document cascades reproduced the dropped fields, including a later
SQL-trigger failure after an earlier memory had already committed.

Lock acquisition now shares the existing rollback/failure-receipt boundary.
Document cascade receipts aggregate pending identifiers and warnings on both
success and later-failure returns. The legacy document service retains its
existing separate transaction boundaries; this change does not claim to make
that compatibility path atomic across every memory.

The original three exact success assertions passed unchanged in the 56-case
compatibility run. The review-contract run first recorded three intended
failures, then the combined deletion/cascade family passed all 59 tests after
the fixes. Logs: `delete-return-contract-{red,green}.txt` and
`delete-review-contracts-{red,green}.txt`. These are focused regressions, not a
completed full-suite result.
