# Account keys, the service gate and the encrypting process (Phase 4C.3B stage S4)

**Status:** implemented and locally verified; default off; not deployed. No customer content is encrypted at this stage.
Everything here uses a synthetic development keyring.

## What this stage adds

| Piece | Where | What it does |
|---|---|---|
| Service gate | migration `0030`, `kalillac.service_gate_shared()` | One row. Every admission takes it shared before any account, key-state or session lock. A later stage's closure takes it exclusively |
| Key state | migration `0030` | `content_deployment`, `content_key_versions`, `account_key_state` (with `key_state_generation`), `account_data_keys`, `account_key_rotations`, guarded by the database |
| Key functions | migration `0030` | `ensure_account_key`, `create_account_key`, `switch_write_version`, `rewrap_account_key`, `retire_account_key`, `initialize_content_deployment`, `register_key_version`: fixed bodies owned by the key-maintenance role |
| Gate in the account authority | migration `0031` | The ten V1 functions that lock an account or session row take the gate first |
| Key service | `kalillac_keys/` | Keyring and startup checks, the first key with authenticated readback, a bounded cache, the start-up order |
| Launcher | `kalillac_server.py` | With account keys on: application import, broker, activation, checks and worker binding before serving; any failure is fatal |
| Document worker | `kalillac_files/worker.py` | `bind_process_launcher`: helpers are created by the broker |

## Settings

| Setting | Meaning |
|---|---|
| `KALILLAC_ACCOUNT_KEYS` | Off by default. `1`, `true`, `yes` or `on` turns the stage on in the launcher and the provisioning tool |
| `KALILLAC_CONTENT_KEYRING_FILE` | The keyring's path. No default |
| `KALILLAC_CONTENT_KEYRING_SYNTHETIC` | Exactly `1`: read the keyring as an ordinary private file (development). Otherwise it is read through the strict protected-file loader (root-owned, the service's group, mode 0440) |
| `KALILLAC_KEY_MAINTENANCE_ROLE` | The NOLOGIN role that owns the key functions. Required by migration `0030`; no default. `tools/provision_deployment.py` creates it with the single owner edge it needs |

With `KALILLAC_ACCOUNT_KEYS` off, the launcher, the application and the worker behave exactly as before, and none of
the cryptographic packages is imported. The migrations still apply: the gate then exists and the account authority
takes it, which changes no outcome.

## Operator steps (development and test databases only)

```
python tools/provision_content_keys.py synthetic-keyring --out PATH --deployment-id UUID --database-instance-id UUID
python tools/provision_content_keys.py register --admin-url-file PATH            # dry run
python tools/provision_content_keys.py register --admin-url-file PATH --apply
python tools/provision_account_keys.py                                           # dry run: counts eligible accounts
python tools/provision_account_keys.py --checkpoint PATH --apply                 # existing-account provisioning
```

The synthetic keyring has no custody, escrow or recovery copy. It must never protect real customer data.

## Start-up lines

| Line | Meaning |
|---|---|
| `ACCOUNT_KEYS_STARTED keyring=synthetic` (or `protected`) | The process boundary is established, the keyring and key schema passed every check, and the worker is bound to the broker |
| `ACCOUNT_KEYS_START_REFUSED code=<code>` | Start-up was refused and the process exits non-zero. It never serves with encryption deferred |
| `ACCOUNT_KEY_NOT_PROVISIONED code=<code>` | A sign-in could not give the account its first key. The sign-in itself succeeded; the next sign-in or the provisioning tool retries |

Codes are fixed words. No line ever carries a key, a nonce, an epoch, a digest, an account id or SQL.

## Limits of this stage

* Linux only. On any other platform start-up is refused when account keys are on.
* The account keys require the V1 account authority (sign-in through `v1_issue_session`).
* Retirement refuses while any ciphertext column exists: the stage that adds the first one supplies the reference scan.
* Deletion follow-up, the sweep and erasure are a later stage. The read-only status reports `pending` or `none`.
* Production key custody, the unlock tool, activation and the production image are later stages.
