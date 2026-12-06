# Interrupted recovery acceptance (v0.5 increment 3)

Base: 3ea7ec510d0b73b572f6dcc39b85e8f55ae84b53, backup retention implementation.
Initial cumulative live acceptance: a74ff14933a8d6c053e779e1ce18578e09fb5baa,
35 PASS / 1 FAIL (R08) / 0 BLOCKED; all A01–A08 passed. Do not release this branch before
PR #4 and all prior increments are integrated and accepted. No production changes.

## Scope and safety contract

New versioned journals identify old/new image refs and IDs, original container ID,
committed container ID, current/project scope and Compose/env fingerprints.
Recovery never invokes restore, recreates a container, prunes images or backups,
or removes staging tags. Legacy journals remain manual-only.
Stopping and committed stages are eligible for opt-in run --apply recovery;
backing_up requires explicit recover --apply after all archive workers have exited.
Deploying/rolling_back (potential new data writes) require manual review and existing restore.
The updater lock does not serialize unrelated Docker operations or guarantee orphan
children have exited. The operator must exclude these throughout recovery.
A crash after journal removal but before email delivery may miss notification;
notification delivery is best effort, not exactly-once. No power-loss guarantee.

## Preconditions

Use disposable Docker/systemd and SMTP fixtures from the previous acceptance.
Run all 61 unit tests under umask 0002, 0022 and 0077, syntax and installer checks,
then all 28 previous cases
(01–13, T01–T07, R01–R08). Record exact commit, commands, exit codes, hashes,
container/image IDs, event traces, notifications and journal contents.
Do not alter product code. Existing tests should use auto_recover=false unless
testing opt-in recovery explicitly. SIGKILL tests must terminate updater children
and confirm no outstanding Docker/Compose/backup workers before resuming.

## New cases

A01. Stop only target; inject interruption just after actual compose stop
returns but before the backing_up journal. Verify original ID remains stopped,
journal stage stopping. Preview recover without --apply must not change data,
journal or container. Manual apply starts same ID, preserves version and data
hashes, verifies HTTP, clears journal; sibling unchanged. No restore/up/image rm.

A02. Kill before stopping or simulate stopping journal with original still
running. Recover checks health without restart. With auto_update=true and
auto_recover=true in actual TOML, run --apply recovers a stopped original and
does not discover/update that service in the same invocation. With default false,
run --apply refuses. run without --apply and upgrade --apply refuse while journal
exists; verify no writes. Verify real timer activation exercises opted-in recovery.

A03. Interrupt backing_up after the journal is written; verify automatic run
refuses even when opted in. Stop/await any residual archive process, then explicit
recover --apply starts same target, retains partial backup and staging ledger.

A04. Interrupt deploying and rolling_back using real fixture data changes.
Automatic and explicit recover refuse and preserve journal, data, image tags
and sibling. Existing explicitly selected manual restore remains usable.
Legacy, malformed, unknown stage and invalid journal identities are refused.

A05. Interrupt after committed journal is durable but before image-history write
(or inject history write failure after successful health). New container remains
healthy; no rollback. Recover checks image IDs, exact committed container,
complete backup and version/Compose hashes; finalizes history exactly once
(idempotent if prewritten), retains new data/version, no restart/rebuild, no image
or backup deletion, clears journal. Test versioned and fixed local output;
staging ledger remains and existing cleanup-staging procedure is separate.

A06. Change versions.env (including sibling key), resolved Compose config, old/new
tag, container ID or committed backup checksum/path. Recovery refuses before
restart/history writes. Restore fixtures to original condition and verify retry.
Health failure after start must retain journal; next retry checks original ID and
does not recreate it. Verify same service data and siblings are unaffected.

A07. Real updater lock contention rejects recover. Check symlink/unsafe journal
or backup paths are refused. No journals/ledgers or Docker state changed by
preview or rejected requests. With no journal, recover is a no-op.

A08. Verify success notification RECOVERED and opted-in failure RECOVERY BLOCKED
in disposable SMTP; existing notifications remain unchanged. Verify actual
systemd timer exit status, no second update that night, no automatic tag/backup
pruning during recovery. SMTP failure does not undo verified recovery.

Report each item PASS/FAIL/BLOCKED with evidence. If precise timing injection
cannot be achieved, mark BLOCKED rather than substituting an unrelated scenario.
