# Transaction recovery acceptance (v0.5 increment 1)

Base: accepted PR #4, commit 8bf9d70aef90fd7de433355b7f240b7f3cc4f905. Merge PR #4 before this increment.

## Commands
- `sudo svc-update backups app`: read-only list of format-3 backup generations and image availability.
- `sudo svc-update cleanup-staging app`: review a recorded staging tag without removal.
- `sudo svc-update cleanup-staging app --apply`: remove only a matching recorded staging reference after deployment recovery. Uses the same CLI lock as updates.

The staging ledger is written before the build and updated with the resulting image ID after the build. An interrupted deployment still requires the existing manual restore procedure. After verified restore, run cleanup-staging. If killed before the image ID was recorded and the tag exists, identity is unknown: refuse automatic removal. An absent tag allows ledger removal. Never delete history tags or bulk prune. Legacy orphan tags without a ledger are outside this feature. No automatic backup deletion. Image MATCH only means a recorded reference resolves to the expected ID, not that all archives or application data are restorable.

## Acceptance
Use a disposable Docker environment. Do not touch production or bypass safeguards. Record exact tested commit, commands, exit codes, container/image IDs, journal/ledger contents and evidence. Run all unit tests and repeat the v0.4 cases 01–13.

1. Successful local build and ordinary rollback: staging ledger and tag are removed, prior history and sibling remain intact.
2. SIGKILL after staging image ID is recorded and deployment has begun: verify both journal and ledger remain. Cleanup must refuse while inflight exists. Restore using the existing CLI; confirm old image, data, HTTP and sibling. Dry run then apply cleanup; confirm only recorded staging tag removed. Check unrelated and history tags remain.
3. Interrupt before ID recorded: if tag exists, cleanup refuses; if absent, apply clears ledger. Do not fabricate identity or use bulk prune.
4. Retag a recorded staging reference to a different image: cleanup refuses. A container referencing the exact staging tag also causes refusal.
5. Run cleanup without --apply: no state change. Existing ledger blocks new applied updates until resolved.
6. Backup inventory: compare MATCH and MISSING_OR_CHANGED against real image IDs, including fixed-output-tag history. Invalid manifests should report UNKNOWN. No backups or images removed by inventory.
7. Simulate Docker image removal failure: ledger must remain for review.

Known limits: the ledger tracks only local-build staging tags, not all deployment artifacts. Candidate output and history tags after abrupt interruption may require manual review. No power-loss durability guarantee, no automatic recovery, no digest monitoring, no retention deletion. Existing backup schema unchanged.

Report PASS / FAIL / BLOCKED for each case. Do not modify product code to achieve a pass.
