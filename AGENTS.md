# Kalillac engineering safeguards

These requirements apply to Codex, Claude Code, other automation, and human operators working in this repository.

## Development boundary

- Run development tools inside the designated Linux development VM as the non-administrative development user. Use the host only to enter the guest. Do not delegate shell, file, provider, or database operations back to the Windows host.
- Keep host filesystem sharing, clipboard file transfers, drag-and-drop, USB passthrough, shared credentials, host command execution, and inbound public access disabled. The development VM receives only audited source and disposable fixtures.
- Keep preview storage and administration, recovery images, backups, and production resources outside the developer's access. Use a fail-closed, administrator-owned egress policy for approved development endpoints. Confirm denied host, preview, backup, and production access after infrastructure changes.
- Keep both encryption flags unset and content encryption and encrypted uploads disabled unless a distinct authorization names the exact environment, commit, and activation scope. Keep providers simulated for development and recovery verification.

## Disposable databases and safe copies

- Create each database test cluster inside the development VM under a newly created private directory. Use loopback or a private socket, a distinct port, synthetic data, and harness-owned credentials. Refuse ambient database URLs, services, preview ports, or external targets.
- Before cleanup, validate the canonical path, expected filesystem, directory ownership and identity, and the harness's disposable marker. Refuse symlinks, junctions, mount crossings, empty paths, and roots. Stop only the cluster started by that harness. Never target preview, recovery, or production storage.
- Use a new empty destination for source transfer. Prefer a verified Git clone, archive, or explicit file copy into that directory. Do not use destructive synchronization. Verify the destination is contained in the intended workspace before writing.
- Preserve owner modifications and accepted checkpoints. Use an isolated branch or checkout for new work. Keep rollback archives outside the development identity's write authority and verify a genuine restore periodically.

## Private preservation

- Preserve substantial unfinished changes at milestones and before risky operations under a dedicated private `backup/unfinished/` branch. Engineering acceptance governs integration, deployment and activation. It is not required before a source-only backup.
- Before a push, verify the exact private repository and ref, the workflow triggers, and the changed paths and newly introduced history. Use explicit staging. Inspect for credentials, customer data, host paths included by accident, database dumps, keyrings, recovery images, environment files, logs and untracked artifacts.
- Refuse any secret-shaped addition that has not been resolved as harmless. Upload only reviewed source and approved synthetic fixtures. Do not push, merge, dispatch, or deploy beyond the owner's authority. Preserve stable branches, tags, and hosted evidence.
