# Customer usage and storage reporting (Phase 4C.3, workstream A)

Two read-only account reports for the customer dashboard:
* `GET /api/account/usage`, extended with the daily response allowance;
* `GET /api/account/storage`, new.

Both report what is **enforced**, from the enforcement code itself. There are no new counters and no migration.

## Authentication and ownership (both routes)

| Situation | Response |
| --- | --- |
| No session cookie, or no live session | `401 {"error": "not_authenticated"}` |
| `X-Kalillac-Account` names another account, `anonymous`, or an unreadable value | `409 {"error": "account_changed"}`. Nothing is read |
| V1 account security on: V1-01 refuses the account (quarantined, unverified, …) | usage and the files-off storage answer: its refusal as it is (`403 account_unavailable`, …); storage with files on: `401 not_authenticated`, because the files authenticator answers every refusal as not signed in, as `GET /api/files` does |
| V1 authorization cannot be established | usage and the files-off storage answer: `503 account_unavailable`; storage with files on: `401 not_authenticated` (as `GET /api/files`) |
| Any method but GET | `405` |

* **Refusal statuses differ between the two routes,** and these are the existing denial behaviours, kept as they are.
  The dashboard must not assume the same status from both:
  * a quarantined account gets **403** from usage, but **401** from storage when files are on;
  * either way, nothing is reported.
* Every report is about the session's own account. Nothing in the request can name another account.
* Every response carries `Cache-Control: no-store`.
* Dashboard reads go through `accountCall` with the expected-account header, as every 4C.2 account read does.

## `GET /api/account/usage`

```json
{
  "usage": {"date": "2026-11-26", "successful_chats": 1, "request_chars": 33, "response_chars": 57},
  "allowance": {"limit": 50, "used": 2, "reserved": 1, "remaining": 47,
                "resets_at": "2026-11-27T00:00:00Z", "tier": "free"},
  "allowance_status": "active"
}
```

`usage` is unchanged. Its `successful_chats` counts only settled responses, so **do not use it for "remaining"**.

`allowance` is produced by `UsageQuota.allowance`: the same service that admits `/api/chat`, Space messages and the
file assistant, with the same clock (the database's), day, limit and counts.

**One snapshot.** The entitlement the limit comes from, the counts, and `usage`'s daily totals are read in one
database statement, on every authentication path. A membership change or a settlement committed while a report is
being produced is either wholly in that report or wholly absent from it. A report never combines an old limit with
newer usage.

| Field | Meaning |
| --- | --- |
| `limit` | Today's responses for the account's **effective** entitlement (an expired Premium counts as Free) |
| `used` | Settled responses, plus responses prepared today whose delivery was not confirmed (they may have reached the customer, so they are never refunded). A response whose send is known to have failed is released by the application and is not counted |
| `reserved` | Requests in flight right now: admitted today, not yet answered, not expired. Not part of `used`. They are released if the request fails, is cancelled or times out |
| `remaining` | `max(0, limit − used − reserved)`, exactly the admission capacity. Admission refuses once `used + reserved` reaches `limit`: `daily_limit_reached` when `used` alone has, otherwise `busy` |
| `resets_at` | The next 00:00 UTC. A response counts on the UTC day it is prepared |
| `tier` | `free` or `paid`: the entitlement `limit` was taken from, in the same read (additive) |

* `used` may exceed `limit` after a downgrade; `remaining` is then 0, never negative.
* **Without daily enforcement** (`KALILLAC_USAGE_ENFORCEMENT_ENABLED` off), there is no limit to report:
  `"allowance": null, "allowance_status": "not_enforced"`. Never fabricated zeros.
* The route exists only where usage metering is on (unchanged). Otherwise it returns `404`, and the dashboard should
  treat that as "not offered".
* **Allowance only, not expense.** These are customer allowance figures. Failed or cancelled requests count nothing
  here, but they may still have incurred provider expense, which is accounted separately (`kalillac_finance`) and
  never shown. No tokens, money or provider figures appear.

## `GET /api/account/storage`

```json
{"status": "active",
 "used_bytes": 5242880, "limit_bytes": 262144000, "reserved_bytes": 0, "remaining_bytes": 256901120,
 "files_used": 3, "files_limit": 300, "files_reserved": 0, "files_remaining": 297,
 "expired_files": 1, "expired_bytes": 1048576, "can_add": true}
```

Produced by `FileStore.usage`, under the owner's lock and by the rules `FileStore.put` enforces. It is never a sum of
`GET /api/files`.

| Field | Meaning |
| --- | --- |
| `used_bytes`, `files_used` | Every stored file with its record, **including expired files awaiting cleanup** (the quota counts them until the retention cleanup removes them) |
| `expired_bytes`, `expired_files` | The part of `used_*` past its availability period (additive). Deleting them frees space at once |
| `reserved_bytes`, `files_reserved` | Uncommitted entries the quota also counts. Never part of `used_*` (details below) |
| `remaining_bytes`, `files_remaining` | Exactly what the next upload may still take: `max(0, limit − used − reserved)` |
| `limit_bytes`, `files_limit` | The quota (250 MB, 300 files by default) |
| `can_add` | Whether this account may add files. A Free account where files need Premium sees its existing files counted, with `can_add: false` (additive) |
| `status` | `active`, or `not_offered` (additive) |

**Reserved storage.** Uploads are serialized per owner. On POSIX (production), a report taken under the owner's lock
never sees an upload in progress. Entries without a record are abandoned partial uploads, which the next upload
reclaims before checking the quota. They are therefore neither used nor reserved, and `reserved_*` is 0. Without
cross-process locking (non-POSIX), the quota counts such entries, so they are reported as `reserved_*`.

**Access.** The same as `GET /api/files`:
* 401 / 409 as above;
* `400 query_not_allowed` with a query string;
* `503 storage_unavailable` when the store cannot be read.

As with `GET /api/files`, a V1 authorization that cannot be established is answered as not signed in (401).

**Without file storage** (`KALILLAC_FILES_ENABLED` off, accounts on), the route is authenticated like every account
read and answers:

```json
{"status": "not_offered", "used_bytes": null, "limit_bytes": null, "reserved_bytes": null,
 "remaining_bytes": null, "files_used": null, "files_limit": null, "files_reserved": null,
 "files_remaining": null, "expired_files": null, "expired_bytes": null, "can_add": false}
```

## Compatibility notes for integration

* **Usage, additive only.** Two top-level keys were added (`allowance`, `allowance_status`), and `allowance.tier`
  beyond the agreed five fields. The agreed five fields are exactly as specified.
* **Storage, flat object.** The response is flat (the agreed eight fields at top level), plus `status`, `expired_*`
  and `can_add`.
* **Unavailable values are `null`.** The agreed integer fields are `null` only in the explicit
  `allowance_status: "not_enforced"` / `status: "not_offered"` states, so check the status first.
* **Usage date with enforcement.** With enforcement on, `usage.date` is the allowance's day (the database clock), so
  both describe the same UTC day.
* **Legacy session path now checks the expected account.** It returns 409 for a mismatched expected account, as V1
  already did. This fixes the gap noted in the 4C.2 acceptance of `c6f8681`.
