# v0.5 release notes

## Accepted baseline

- Product commit: `33763ea698ff484ad76b31ae46b737f0c7fbb36c`
- Acceptance date: 2026-12-06 JST (operator-reported isolated Docker verification)
- Unit tests: 61/61 under each of umask 0002, 0022 and 0077.
- Live acceptance: 36 PASS / 0 FAIL / 0 BLOCKED (01–13, T01–T07, R01–R08, A01–A08).
- R08: actual root updates, automatic rollback and manual restore preserved mode 0664/0640 and non-root UID/GID. Candidate and backup artifacts remained 0600; newly created backup directories 0700 under umask 0002.
- SMTP notifications, SMTP failure isolation and real systemd timer execution/recovery were exercised.
- Production services and product code were unchanged during operator acceptance.

The release documentation is separate from the tested product tree. The above validation covers the isolated fixtures, not every possible application or production deployment.

## Changes

- Local builds: optional Git clean/HEAD guard; prepare the build before stopping the target; notify on preparation failure.
- Transaction recovery: persistent staging identity, guarded temporary tag cleanup, backup inventory and strict image/manifest validation.
- Backup retention: explicitly invoked pruning only, with count and age thresholds, verified generations and an image availability gate.
- Interrupted recovery: opt-in safe-stage recovery; no automatic data restoration of ambiguous interrupted deployments.
- Project env metadata: retain existing POSIX mode, UID and GID during atomic version replacement; keep new backup artifacts private.

## Upgrade checklist

1. Review [the operations manual](README.md) and preserve the current program, configuration and independent application backups. Stop the updater timer before upgrading; verify no live transaction or orphan worker exists.
2. Use `bash install.sh --dry-run`, then the normal installer (without `--enable-timer`). Existing config.toml is preserved, and the timer stays disabled.
3. For applied local builds, explicitly set `local_build.exclusive_staging_namespace = true` only when all other Docker tag writers are excluded. Do not silently enable auto-update or auto-recovery.
4. Keep `auto_update = false` initially. Use status/check, a dry-run upgrade, an isolated update and a restore drill; verify data and application health before enabling automation on one low-risk service.
5. Review backup and image retention together. Manual backup pruning requires both `keep_backups` and `backup_retention_days`. Do not change permissions on old backups blindly.

## Limits

- Public Docker Hub version tags only; no same-tag digest monitoring or private registry support.
- Backup format 3 only; format-2 backups require the original tooling.
- Docker tag deletion is not atomic with an expected image ID; external Docker writers must be excluded. Unknown staging state and ambiguous interrupted deployment require manual review.
- Backup pruning is never automatic; retained image availability is not proof of full application restorability.
- No guarantee of power-loss atomicity, exactly-once email delivery, inode identity or extended ACL/xattr preservation.
- Directories and configuration must be trusted; Docker access is root-equivalent. Use independent, tested backups.

Acceptance procedures: [local builds](local-build-acceptance.md), [transactions](transaction-recovery-acceptance.md), [backup retention](backup-retention-acceptance.md), [interrupted recovery](interrupted-recovery-acceptance.md).
