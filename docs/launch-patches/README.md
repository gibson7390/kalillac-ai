# Launch patches for reserved checkpoints

Reserved checkpoints are not merged, cherry-picked or modified on this branch: that waits for the owner's
authorization. The corrections that the launch needs in them are kept here as patches, each against its exact
checkpoint, so they can be reviewed now and applied after the authorized merge (docs/LAUNCH_INTEGRATION.md).

## ops-645698d-F1-F2-F3.patch

* **Base.** `645698d` (operational monitoring). Applies cleanly to it with `git apply --index`. The tree it
  produces is `ef79d2ac46a79ffd548990673584bc522db7b886`.
* **SHA-256** of the patch: `b859c56b7b6013bf80a7215a89aa6ba5aa292a8b64c8486026037b9634259ad6`.
* **Size.** 27 files, +1290/−99.
* **Also applies** to the predicted merge release/launch-0034 + `0255f64` + `645698d`. This was checked with
  `git merge-tree` and `git apply --cached --check` on a scratch index; no ref was written.

| Finding | Was | Now | Tests |
| --- | --- | --- | --- |
| **F-2** forged recovery receipts (B-13) | `ops_record_recovery.py` trusted the piped line. A forged `contents_verified` line cleared `backup_verified_missing`, and a replayed `backup_created` line made a stale backup look fresh. | `kalillac_ops/recovery_attest.py`. A success counts only if the point it names is COMPLETE in the collection and signed by the backup producer; the time recorded is the signed manifest's `created_at`. `contents_verified` and `restored_isolated_review_required` also need the recovery operator's SSH attestation over the exact line, made within 15 minutes. Successes without evidence are refused (exit 2) and recorded nowhere. Legacy ledger entries are ignored. Failures need no evidence. | `candidate/tests/test_ops_recovery_evidence.py` (16), `test_ops_collect_api.py` |
| **F-3** excessive financial-data access (B-14) | The monitoring login read `account_id` in `finance_reservations` and `finance_account_buckets`. | Column grants on both tables exclude `account_id`. No database object is added. `kalillac_ops/finance_view.py` computes monitoring's finance findings without that column. `monitor_role.verify` refuses a login that can read `account_id`, reads a column beyond the allowlist, or lacks an allowlisted column. Per-account drift stays in the operator's finance report. | `test_ops_monitor_role_pg.py` (PostgreSQL), `test_ops_access_boundaries.py` |
| **F-1** monitoring authority isolation | The application, ops_check and the ops API shared one user and one state directory, so a compromised application could edit or clear alerts. | ops_check, the ops API, the recorder and the forwarder run as `<OPS_USER>`, with private state in `/var/lib/<unit>-ops` (0700). The application writes only its snapshot and job heartbeats into `<STATE_DIR>/ops`, a 2750 directory of the ops group; files there are 0640 (`KALILLAC_OPS_SNAPSHOT_GROUP_READABLE`, `KALILLAC_OPS_APP_SNAPSHOT_DIR`). No other file mode can be requested. | `test_ops_collect_api.py::test_a_separate_monitoring_user_…`, `test_ops_access_boundaries.py` |
| External alert delivery (prepared, off) | Only a local outbox; nobody was notified. | `tools/ops_forward_outbox.py`, which sends one allowlisted notification per outbox file to ONE channel: an HTTPS webhook or an SMTP relay. The default is `none`: nothing is selected or contacted. Supporting files: `deploy/ops/alert-delivery.env.example` and the `kalillac-ops-forward` service and timer templates. | `test_ops_forward_outbox.py` (17) |

**Detection at launch** (existing rules, unchanged):

* service unavailable: `app_unavailable`, `database_unavailable`;
* backup failure: `backup_failed`, `backup_verified_missing`, `backup_age_excessive`;
* financial safeguard failure: `financial_safeguard_failure`, `spending_hold_active`, `provider_cost_anomaly`.

A host that is down sends nothing, so an outside check is still needed (owner decision OPS-11).

**Local evidence** (Windows; no SQLAlchemy, FastAPI or PostgreSQL): stdlib fixture shim, not pytest.

| Suite | Passed | Failed |
| --- | --- | --- |
| `test_ops_recovery_evidence` | 16 | 0 |
| `test_ops_forward_outbox` | 17 | 0 |
| `test_ops_access_boundaries` | 10 (+1 POSIX-only) | 0 |
| `test_ops_collect_api` | 63 | 2 |

* The 2 `test_ops_collect_api` failures need `pytest.importorskip` and the missing dependencies.
* `test_ops_checks`, `test_ops_metrics_integration` and `test_ops_events_alerts` show identical pass/fail counts with
  and without the patch. Their failures are the missing dependencies and Windows symlinks.
* Acceptance requires `ops-monitoring-verification` at the integration commit. Its file list and minimum (300)
  are updated in the patch.

## Disaster recovery (`0255f64`)

No patch is needed for the launch schema. The DR tool is unchanged. It is used by:

* `deploy/release/window.sh`, which creates the recovery point after the fence and verifies it with
  `recoverycheck.py`;
* `deploy/release/restorecheck.py`, which qualifies a restored database before any service;
* `deploy/release/tests/launch-schema-rehearsal.sh`, which needs `deploy/recovery` in the tree, so it runs only
  after the authorized merge.

The account-security patch `docs/dr-patches/0255f64-account-security.patch` on `19f6074` applies to 0035+
schemas only. It is not part of the 0034 launch.
