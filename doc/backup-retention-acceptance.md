# Backup retention acceptance (v0.5 increment 2)

Base: accepted 594977a78d1ba54cdcb9dd890d24cc45f4ef0a08 (36 unit tests and all 20 live acceptance items PASS).
Release prerequisite: PR #4 and the previous accepted increment must be integrated before this branch. Do not merge or deploy automatically.

## Scope
Manual backup pruning only. Existing image retention, recovery and timer behavior remain unchanged.
Two thresholds must be explicitly configured per service: keep_backups >= 1, backup_retention_days 1..36500.
Both omitted disables pruning. Only verified format-3 generations beyond the newest count AND older than the UTC completion-age threshold are eligible.
Unverified generations never count toward that minimum and are never removed.
At least one retained verified generation must have a matching local image (not proof of full restorability).
No image deletion, no automatic execution, no changes to live data, no recovery of an interrupted prune.

## Test preconditions
Use the same disposable Docker environment and earlier test harness.
Record exact commit and environment, actual CLI arguments/exit codes, Docker IDs/events, backup and data hashes.
Use genuine backups from upgrades, including mixed RW bind/named volumes; to simulate age, clone only disposable generated backups into timestamp-named directories and consistently change manifest created_at (no data changes).
All artifact files/directories must be owned by the updater user and not group/world writable. No uncontrolled backup writers or Docker tag changes during apply.
Run all 46 unit tests, installer/syntax checks, and repeat all 20 previous acceptance items (Case 01–13/T01–T07). Use the existing exclusive staging namespace requirement.

## New acceptance cases

R01. No policy: preview and apply are no-ops, all data and images unchanged. Invalid half-config, Boolean, zero, or negative count/age: CLI exits 1 with no deletion. Actual TOML must be used.

R02. Policy keep_backups=2 and backup_retention_days=30. Create at least four verified generations including two recent, one recent outside count and one expired outside count (use distinct valid timestamps). Preview displays KEEP and WOULD_PRUNE; verify directory contents and hashes unchanged. Test an all-expired set as well: newest two must remain. Apply removes only eligible generations and prints PRUNED; after apply use backups and restore a retained generation. Verify old ID, version, data hashes and HTTP 200, sibling unchanged. No Docker write operations during prune itself.

R03. Use real old images and fixed-output-tag history. If none of the retained verified backups have a matching actual image ref, preview/apply refuse, even if an expired candidate has a matching image. Retag or remove only test fixture images to simulate mismatch; do not touch production. Verify retained backup with a history-tag match permits pruning even when fixed output now points to another image. Test image availability change before deletion if feasible; no removal on detected change.

R04. Preserve incomplete generations, non-object/wrong-service or invalid manifests, mismatching checksums, malformed tar, unexpected files, hardlinks and symlinks, including symlinked generation directory. Use sentinel files outside root and sibling service backups; their hashes must stay identical. If possible test real same-device bind mount inside an expired generation: must not be removed. Verify unverified generations do not count toward minimum retention. Do not modify the product to make these pass.

R05. Existing inflight.json or staging.json (even malformed) blocks both preview/apply. An interrupted .prune-* quarantine also blocks both. Verify real updater flock contention refuses cleanup. No live data changes.

R06. Inject an unlink failure after selecting and renaming an expired generation. CLI exits nonzero; hidden .prune-* quarantine remains, no retained or sibling data changed. Subsequent prune refuses until manual review. Do not delete the quarantine with the product. Record the actual remaining files. Crash interruption may leave partial deleted contents; this command is not atomic across all files or generations.

R07. Verify a timer/update with retention configured does not invoke backup pruning. Apply is the only deletion path. Run successful local build with both policies configured; previous checked backup and its data remain. Existing SMTP/timer case remains gated on 01–12.

R08. Verify service-directory symlink and group/world-writable directory refusal, and generation file permission preservation. New backups' versions.env copy is mode 0600 even if project versions.env is group-writable; source file mode unchanged. No effects on backups of other services.
For the phase-3 R08 regression, use a disposable project versions.env owned by a
non-updater UID/GID with mode 0664 (also test 0640), run the updater as root,
and capture stat -c '%a %u %g' before and after successful update, automatic
rollback and explicit restore. All three must preserve the original mode, UID
and GID while changing only the intended version variable. Confirm candidate
and backup env files are 0600, all new backup archive/manifest files are 0600
and newly created backup root/service/generation directories are 0700, including
under umask 0002. Do not repair insecure existing entries or relax validation.
Extended ACLs, xattrs and inode identity are outside this POSIX metadata contract.

## Known limits
Backup age is based on UTC completion timestamp, not mtime. Checksum/ID verification is not an end-to-end recovery guarantee. Independent Docker history pruning can make older backups unusable.
The CLI lock protects cooperating updater operations only. External filesystem and Docker writers must be excluded. No automatic retention scheduler, no image deletion, no global quota, no automatic repair of quarantine and no power-loss durability guarantee.
Use an independent verified backup before deleting generations. Report PASS/FAIL/BLOCKED for each case and preserve evidence; do not change product code or production configuration.
