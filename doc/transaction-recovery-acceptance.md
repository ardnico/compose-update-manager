# Transaction recovery acceptance (v0.5 increment 1, revision 2)

Base: accepted PR #4, commit 8bf9d70aef90fd7de433355b7f240b7f3cc4f905. Merge PR #4 before this increment.
Previous acceptance of 844194c3ed45af64523af65278ad4d79c33b6ddf: 16 PASS / 3 FAIL / 1 BLOCKED (Case 10, T04, T06; Case 13 blocked).

## Safety contract and migration

Docker Engine image removal takes a name or ID, not an atomic expected-ID condition.
A tag can be changed after any final client-side lookup and before Docker executes
removal. Rechecking or using the updater's filesystem flock does not eliminate this
race. Removing by ID is not equivalent to removing just one of several tags.

For every local-build test fixture (including the real timer fixture), add
`exclusive_staging_namespace = true` in its existing `[services.NAME.local_build]`
table; reserve svc-update-build:* exclusively for this updater in the isolated daemon.
Without this explicit configuration, applied local builds refuse before Docker mutations;
check and dry-run continue to work. The setting does not enforce a Docker lock.

- `sudo svc-update backups app`: read-only list of format-3 generations and image availability.
- `sudo svc-update cleanup-staging app`: review the recorded staging tag.
- `sudo svc-update cleanup-staging app --apply`: clear ledger if tag is absent; refuse existing tag.
- `sudo svc-update cleanup-staging app --apply --exclusive-docker`: remove a verified existing tag only when the operator has excluded competing Docker operations for the entire cleanup. This assertion is not an enforced lock. If exclusion cannot be established, do not pass it.

The staging ledger is written before the build and updated with the resulting image ID
before Git post-build validation. A normal Git guard rejection can therefore clean up
its tagged output. An interrupted deployment still requires manual restore. If killed
before the image ID was recorded and the tag exists, refuse removal. Missing/changed ID,
tag use by a container and interrupted deployments are also refused even with the
exclusive flag. No history tags or legacy orphan tags are reclaimed by cleanup-staging.
No automatic backup deletion. MATCH does not prove backup integrity or restorability.

## Acceptance

Use a disposable Docker environment. Never touch production or bypass safeguards.
Record exact commit, commands, exit codes, container/image IDs, journal/ledger contents,
and evidence. Run all 36 unit tests (or the actual count if increased), then repeat v0.4
cases 01–13 including unit, systemd and installer checks. For Case 10, induce a real HEAD
change during successful build and assert staging ID was persisted before the postcheck;
verify nonzero exit, ABORTED, no target stop, no remaining tag/ledger, unchanged data
and version. Return to a clean Git state and repeat on the SAME project; require success.
Case 13 is still gated on cases 01–12.

T01. Successful local build and ordinary rollback: staging ledger and tag are removed,
prior history and sibling remain intact. In an additional fixture remove the exclusive
namespace setting and verify applied local builds fail before any Docker operation,
with no ledger, no version/data changes; dry-run still works.

T02. SIGKILL after staging ID recorded and deployment begun: both journal and ledger remain.
Cleanup refuses while inflight exists (including with the exclusive flag). Restore using
the existing CLI; confirm old image, data, HTTP and sibling. Then dry-run; ordinary apply
must refuse an existing tag. Under exclusive control, apply with --exclusive-docker;
confirm only recorded staging tag removed. Unrelated and history tags remain.

T03. Interrupt before ID recorded: if tag exists, both ordinary and exclusive apply
refuse; if absent, ordinary apply clears ledger. Do not fabricate identity or bulk prune.

T04. (a) Retag the recorded staging reference to a different image: refuse even with
--exclusive-docker. (b) A container referencing the staging tag also causes refusal.
(c) With no exclusive flag, inject a retag after initial lookup (e.g. pause at the
container inspection boundary). Verify exit 1, no image rm requested, replacement reference
and ledger intact. The old rm-race hook waiting for entry into Docker rm cannot be reused:
its absence is now the required result. (d) With exclusive flag, inject a change before
the final identity lookup and verify refusal and preservation. Do NOT claim atomic
protection after the final check: deliberately violating the exclusive-access contract
by retagging inside rm remains unsupported; record this as a limitation rather than a pass
for atomic deletion. If a test cannot exclude writers, it must not execute exclusive cleanup.

T05. Cleanup dry run: no state change. Existing ledger blocks new applied updates.

T06. Backup inventory: valid retained/missing/changed references and fixed-output history
behave as previously. Invalid JSON, array, null/short/invalid ID, invalid reference type and
invalid old_version report UNKNOWN per generation; zero exit, including subsequent valid
generations. Verify no changes to archives, images or data. Attempt restore with a null ID
in a disposable backup; refuse before stopping the target or writing data.

T07. Under exclusive control, inject rm failure using --exclusive-docker: ledger and
tag must remain, nonzero exit.

Known limits: staging ledger tracks only local-build staging tags, not all artifacts.
Docker exclusivity is operational, not enforced by this tool; other managed output/history
tags also require coordination with external writers. Candidate output and history tags after
abrupt interruption may require manual review. No power-loss durability guarantee, no automatic
recovery, no digest monitoring, no retention deletion. Existing backup schema unchanged.

Report PASS / FAIL / BLOCKED for each case. Do not modify product code to achieve a pass;
include the explicit operational limitation in the acceptance report.
