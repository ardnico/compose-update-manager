# Local build acceptance

Use a disposable Compose project, never production data. Disable the timer and take an independent backup first. Record the tested commit, Docker/Compose versions, command exit status, image IDs, container IDs, data checksums and journal state. Do not enable unattended updates until all required cases pass.

## Example configuration

Dockerfile:

    ARG BASE_IMAGE
    FROM ${BASE_IMAGE}
    # Add the application as appropriate.

Compose target:

    image: my-app:${APP_BASE_VERSION}
    build:
      context: ./app
      args:
        BASE_IMAGE: busybox:${APP_BASE_VERSION}

versions.env contains APP_BASE_VERSION with an existing exact numeric tag. Create an empty .env if needed. Configure image = "busybox", version_variable = "APP_BASE_VERSION", compose_service = "app", policy = "patch", auto_update = false, and [services.app.local_build] base_argument = "BASE_IMAGE". Use a real HTTP-serving test application and a localhost health endpoint. Optional require_clean_git = true rejects dirty Git trees and checks HEAD before and after build. It does not freeze files, ignored content, external contexts or dependencies. Exclude runtime data and secrets from the build context using .dockerignore.

## Required cases

1. Run python3 -m unittest discover -s tests -v; record output. Check bash syntax and installer dry run.
2. Baseline: start a target and independent sibling, with separate writable data. Record IDs, restart counts, checksums and versions.env.
3. Check and dry run: verify selected base version and no container or data changes.
4. Successful build/update: verify build completes before target stops, target image ID matches candidate, sibling ID and data unchanged, and health succeeds.
5. Build failure: deliberately fail a Dockerfile instruction in the disposable project. Verify old target never stops and version/data unchanged.
6. Post-deploy failure: use a candidate-only application fault that causes health failure (old image must remain healthy). Verify old image ID and data restored, sibling remains running, journal cleared, nonzero exit.
7. Shared writable storage: verify rejection before stopping the target.
8. Manual restore after sibling upgrade: restore the target's backup and ensure sibling's newer version variable and container remain unchanged.
9. Fixed output tag: repeat successful and failed update with a fixed local output tag; verify rollback uses retained image ID, not a rebuild.
10. Optional Git guard: dirty tracked or untracked file must reject build; clean checkout must proceed. Do not claim this guarantees immutable build context.
11. Interrupted transaction: in disposable environment only, simulate interruption after backup; next update must fail closed. Inspect journal and recover manually.
12. Retention: verify retained old image exists for planned restore; older backups may require separately saved images.
13. Verify success/failure mail and timer only after previous cases pass.

## Report

For each case record PASS / FAIL / BLOCKED, commands, expected/actual, evidence paths and remaining risks. Do not silently fix the test environment or modify production. Report same-tag digest changes, immutable Git snapshots, external DB consistency and multi-stage base discovery as out of scope for this increment.
