# Transactional email delivery

Account recovery and account email verification send email through a provider-neutral
gateway (kalillac_accounts/email_gateway.py). Resend is the first and only adapter
(kalillac_accounts/resend_gateway.py). It is backend-only and default-off, and production
remains off: this slice includes no production activation, live provider call, webhook
processing, DNS change, UI, account rollout or deployment.

## Activation boundary

The application builds a gateway only while KALILLAC_ACCOUNT_RECOVERY_ENABLED or
KALILLAC_ACCOUNT_EMAIL_VERIFICATION_ENABLED is on. While both are off, nothing
email-related is imported and provider settings are ignored. While either is on, these
must validate before any route is installed, or startup fails naming the setting (never
its value):

- KALILLAC_EMAIL_PROVIDER: exactly `resend`. Blank and unknown values are refused.
- KALILLAC_RESEND_API_KEY: `re_` followed by a nonempty RFC 6750 `b64token` (letters,
  digits and `- . _ ~ + /`, then optional trailing `=`), at most 256 characters. This
  checks only that the value is safe as an HTTP Bearer credential (no whitespace, CR/LF,
  control or other header-unsafe characters); it does not assume Resend's key format or
  estimate entropy.
- KALILLAC_EMAIL_FROM: the existing account-email rules, and one plain address (no
  display name, comma, bracket, quote or space). Messages are sent as
  `Kalillac AI <address>`.

Each feature's own settings (accounts, database, recovery or verification URL) are still
validated by its router. Building the gateway constructs no HTTP client and contacts no
provider. The recovery and verification services know only the gateway protocol.

## HTTP contract

One request per gateway call, no retries:

- POST https://api.resend.com/emails (fixed in code; not configurable by environment, so
  there is no arbitrary outbound-request surface; proxy and certificate environment
  variables are ignored);
- headers: Authorization: Bearer <key>, Content-Type: application/json,
  Idempotency-Key, Accept: application/json, Accept-Encoding: identity;
- JSON body with exactly `from`, `to` (one address), `subject`, `text` and `html`. No
  attachments, CC, BCC, tags, scheduling, templates, audiences or tracking options.

Success is only HTTP 200 with an uncompressed `application/json` body of at most
4096 bytes that is exactly `{"id": "<1-128 letters, digits or hyphens>"}`. The id is
validated and discarded. Any other status (including every redirect, which is never
followed), content type, encoding, size or shape is a failure. If Resend adds response
fields, deliveries fail closed until the adapter is reviewed and updated.

## Bounds

- timeouts: connect 1.5 s, write 1.0 s, read 2.0 s, pool 0.5 s;
- the whole attempt, including DNS, which socket timeouts do not cover, runs in a worker
  thread that the caller waits on for at most 5 seconds;
- at most 4 attempts in flight per process; beyond that, a send fails at once;
- the response body is streamed and reading stops at 4096 bytes or the deadline.

An attempt abandoned at the deadline may still deliver. That is safe: the caller has
already treated it as failed and rolled issuance back, so the link is unusable.

## Idempotency

Keys are `kalillac-email-v1/<purpose>/<hex>`, at most 101 characters:

- password-reset and email-verification: SHA-256 of the version, purpose, recipient and
  link. An explicitly repeated identical message reuses the key; every new link gets a
  new one. The key reveals no address, link, token or key.
- password-changed: a random UUID per notification, because there is no credential or
  stable event id.

No automatic retry exists; the key prepares for a separately reviewed retry policy.

## Messages

Three short transactional messages, each plain text plus self-contained HTML
(kalillac_accounts/email_messages.py): reset password (30-minute single-use link),
password changed (no link; directs the recipient to start account recovery if they
didn't make the change), and verify email (24-hour single-use link). All dynamic values
are HTML-escaped; the credential URL is the only link and is used exactly as given. No
images, fonts, scripts, stylesheets, tracking, link rewriting, marketing copy or
unsubscribe link. Rendered messages are never logged or persisted.

## Errors and privacy

Every ordinary failure (timeout, transport error, refusal, status, malformed or oversized
response, full in-flight slots, invalid recipient or link) raises EmailDeliveryError with
the fixed message EMAIL_DELIVERY_FAILED and no cause or context. The adapter logs
nothing. API keys, addresses, links, tokens, idempotency inputs, rendered content,
provider responses and message ids never appear in exceptions, logs or events, and
nothing from a response is stored. KeyboardInterrupt, SystemExit and other
BaseException values propagate unchanged.

## Transaction semantics (unchanged)

- Password-reset and email-verification delivery stay inside the issuance transaction,
  while the account row is locked; a delivery failure rolls issuance back.
- The password-changed notification is sent after the reset commits; its failure never
  undoes the password change or session revocation.
- Locks, PostgreSQL transaction timeouts, token hashing and lifetimes, throttling and
  rollback behaviour are unchanged.

## Testing

Tests use only injected fake transports (httpx.MockTransport): no API key, DNS lookup,
Resend account or internet request. The test API key value is an obvious fake.
tests/conftest.py also blocks every non-loopback connection.

## Configuration and verification (Resend)

This is the procedure for operations requirement OPS-13 (`docs/OPERATIONS_MONITORING.md`): the e-mail provider
that account recovery (profile C2) and any later e-mail verification depend on. It changes no code. Each
environment has its own key. Staging is done and verified first.

### 1. The sending domain

The owner chooses `<SENDING_DOMAIN>` (owner decision EMAIL-1, below): the production domain or a subdomain
of it, used only for this mail. In the Resend dashboard, add the domain under **Domains**. Then publish in
DNS **exactly** the records Resend shows for it (names and values are copied from there, never retyped from
here; the forms below are what Resend shows at the time of writing):

| Purpose | Type and name | Value |
| --- | --- | --- |
| DKIM (signature) | `TXT resend._domainkey.<SENDING_DOMAIN>` | the public key Resend shows (`p=...`) |
| SPF (the bounce domain Resend sends from) | `TXT send.<SENDING_DOMAIN>` | `v=spf1 include:amazonses.com ~all` (as shown) |
| SPF / bounces | `MX send.<SENDING_DOMAIN>` | the `feedback-smtp.<region>.amazonses.com` host shown, priority 10 |
| DMARC (owner decision EMAIL-2) | `TXT _dmarc.<SENDING_DOMAIN>` | start with `v=DMARC1; p=none; rua=mailto:<owner's report mailbox>` |

Records proxied through Cloudflare must be **DNS only** (grey cloud). Do not add a second SPF record on a name
that already has one: merge the `include:` into the existing record.

**Confirm:**
* Resend shows the domain as **Verified**.
* From any machine, each of these returns the value published above:
  `dig +short TXT resend._domainkey.<SENDING_DOMAIN>`, `dig +short TXT send.<SENDING_DOMAIN>`,
  `dig +short MX send.<SENDING_DOMAIN>` and `dig +short TXT _dmarc.<SENDING_DOMAIN>`.
* The first message received in step 4 shows `spf=pass`, `dkim=pass` (with `d=<SENDING_DOMAIN>`) and
  `dmarc=pass` in its `Authentication-Results` header. In Gmail, use *Show original*.

### 2. A sending-only API key, outside the repository

In Resend, **API Keys → Create**:
* permission **Sending access**, never *Full access*;
* domain restricted to `<SENDING_DOMAIN>`;
* one key per environment, named for it (`kalillac-staging`, `kalillac-production`).

The value (`re_...`) is shown once. It goes straight into the environment's root-only file and nowhere else:
not the repository, not a ticket, not a chat, not the evidence.

* **Staging:** `DIR/private/provider-keys.env` (root:root 0600; `deploy/staging/README.md`, step 5), as the
  line `KALILLAC_RESEND_API_KEY=re_...`. The staging unit loads it as its third `EnvironmentFile`. The
  staging preflight (`tools/staging_preflight.py`) requires that line, and refuses any key line in
  `settings.env`.
* **Production:** profile C2 (`deploy/release/profiles/C2-recovery.env.template`) lists
  `KALILLAC_RESEND_API_KEY`, `KALILLAC_EMAIL_PROVIDER`, `KALILLAC_EMAIL_FROM` and
  `KALILLAC_ACCOUNT_RECOVERY_URL` in `PROFILE_CHANGES`. The operator adds these four names, with the owner's
  values, to the production service's existing `EnvironmentFile` before `reconfigure.sh apply`.

**How the key actually reaches the application.** The application reads `KALILLAC_RESEND_API_KEY` from its
process environment only (`kalillac_accounts/email_provider.py`). It is **not** a systemd credential: systemd
reads it from an `EnvironmentFile` line at each start and places it in the process environment. The process
environment is readable by root and the service user (`/proc/<pid>/environ`). It is protected as follows:
* **Not in the repository.** Templates name the setting, never a value. Staging's preflight refuses a key line
  in `settings.env`.
* **Not world-readable.** Before C2 or any later profile, `reconfigure.sh` runs `credential_probe.py env-secret`
  against the unit's typed configuration. It refuses the key in `Environment=`, whose value
  `systemctl show` prints to any local user, or in `PassEnvironment=`. It also refuses an `EnvironmentFile` that
  names the key unless that file is a regular, root-owned file with mode 600 or 400. Staging's
  `provider-keys.env` is root:root 0600 for the same reason.
* **Not in logs or evidence.** The tooling prints names only. `envcheck.py`'s restart snapshot stores
  `sha256(NAME=VALUE)` per variable, never a value. The application's configuration errors name the setting,
  never the value. `reconfigure.sh` allows exactly the profile's names to change at the next start.

Rotation: create the new key, replace the line, restart the unit (staging), or apply the change at the next
authorized restart (production). Delete the old key in Resend once the new one has delivered a message.
After any suspected exposure, delete the key in Resend first.

### 3. Settings

* `KALILLAC_EMAIL_PROVIDER=resend`.
* `KALILLAC_EMAIL_FROM=<address>@<SENDING_DOMAIN>`: one plain address at the verified domain (no display
  name; messages are sent as `Kalillac AI <address>`). Staging's template placeholder is `HOST_EMAIL_SENDER`.
* `KALILLAC_ACCOUNT_RECOVERY_URL=https://<host>/account/recovery/confirm`.

With recovery or verification on, start-up refuses an invalid value and names the setting, never the value.

### 4. Staging verification (required before C3)

On staging with profile C2's settings (recovery on), run `deploy/release/recovery_staging.py`. It is
documented in its docstring and in `deploy/release/README.md`, "Commercial activation":

1. Prepare:
   * a test customer whose e-mail is **verified** and whose mailbox the owner can read, with its current
     password;
   * a closed (deletion-requested) account;
   * an account whose e-mail is not verified.
2. `KALILLAC_STAGING_PASSWORD=... python -I -B recovery_staging.py request --base-url https://<staging host>
   --email <customer> --state <dir> --closed-email <closed> --unverified-email <unverified>
   [--access-credential <root-only Access header file>]`. It must print
   `RECOVERY_STAGING_REQUESTED`, and every request must answer the same `202`.
3. Read the customer's reset e-mail:
   * check its headers (section 1);
   * check that the link points to `KALILLAC_ACCOUNT_RECOVERY_URL`;
   * save the token (or the whole link) in a file only the owner can read.

   Confirm that the closed and the unverified account received **nothing**: check their inboxes, and check
   Resend's log, where no message to them may appear.
4. `KALILLAC_STAGING_PASSWORD=<old> KALILLAC_STAGING_NEW_PASSWORD=<new> python -I -B recovery_staging.py
   complete --base-url ... --email <customer> --state <dir> --token-file <file> --release-commit <40 hex>
   --no-email-for-closed-and-unverified-confirmed`.

**Pass criteria** (all of them):
* the tool exits 0 and prints `RECOVERY_STAGING_PASSED <base> <commit>` with the attestation line;
* the domain is Verified, and the three authentication results above are `pass`;
* the "password changed" notification arrived after the reset;
* Resend's log shows exactly the messages sent to the customer: the reset and the notification;
* the key in use has *Sending access* for `<SENDING_DOMAIN>` only.

Any failure line (`RECOVERY_STAGING_FAILED ...`, exit 1) or refusal (exit 2) fails the step.

**Evidence to keep** (outside the repository):
* the tool's output (it holds no password, token or cookie);
* the screenshots of the domain's Verified status and the key's permission (the value is never shown again);
* the `Authentication-Results` header lines;
* the date, the commit and the staging host.

Then the owner writes the attestation to `$ROLLBACK_PARENT/recovery-staging.approved` (root 600), as the
tool prints it. Delete the token file and the state directory.

Staging sits behind Cloudflare Access. With `--access-credential <file>` (both phases), the tool sends the
Access service token from the root-only two-line header file that `deploy/staging/CLOUDFLARE-ACCESS.md`
describes. It never takes the token from the environment and never prints it. Without that option, the tool
must run from a machine whose requests reach the staging API through the Access policy. A redirect (an Access
login) is refused, never followed: the step fails at the edge.

### Owner decisions

| Id | Decision | Placeholder |
| --- | --- | --- |
| EMAIL-1 | The sending domain and the `From` address (production and staging) | `<SENDING_DOMAIN>`, `<address>` |
| EMAIL-2 | DMARC policy and report mailbox: when to move from `p=none` to `quarantine` or `reject` | `p=none` until reports are clean |
| EMAIL-3 | **Bounce and complaint policy.** No provider webhook is processed, so the application never learns of a bounce or complaint. Decide who reviews Resend's log and suppression list and how often, what happens to an account whose address hard-bounces or complains (for example a support follow-up, or no action), and whether replies to the `From` address are read. | **OWNER DECISION, not made** |

Still open beyond this procedure: shared multi-worker throttling, which matters only if production ever runs
more than one worker (`ACCOUNT_RECOVERY.md`, "Throttling").
