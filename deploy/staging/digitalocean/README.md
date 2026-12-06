# Temporary DigitalOcean staging server: execution plan (for owner approval)

For the owner, who authorizes the spending, and the operator, who runs it. Nothing here has been purchased,
provisioned or contacted. Every step that costs money, touches a provider or needs a secret starts only on the
owner's written authorization. The rehearsal procedure itself is unchanged: `deploy/release/STAGING_REHEARSAL.md`.
This plan only puts it on a short-lived server and fixes the order so the server runs as briefly as possible.

Files prepared here (no secret in any of them):

| File | What it is |
| --- | --- |
| `cloud-init.yaml` | First-boot setup: packages, no default PostgreSQL cluster, the default Nginx site removed |
| `nginx-staging.conf` | The staging site, listening on loopback only for the Cloudflare Tunnel |
| `staging.env.draft` | Staging's own values for the release tooling's environment file. Completed on the server (section 4, step C5). Its 33 values are known keys, and the real `staging_environment_ok` accepts them (checked through `test_staging_environment.py`'s harness, 2026-12-06) |

## 1. Shape of the server and why it stays isolated

| Item | Value |
| --- | --- |
| Droplet | Basic, Regular, 2 vCPU, 4 GiB, 80 GiB SSD, Ubuntu 24.04 LTS, $0.03571 an hour, billed per second |
| Region | Any region, but in a **new VPC** of its own (`kalillac-staging-temp`). Never production's VPC, so production's private network is unreachable |
| Inbound | DigitalOcean Cloud Firewall (free): TCP 22 from the operator's current public address only. Nothing else, not even 80 or 443 |
| Outbound | The same firewall: TCP 443, TCP 80 (packages; remove it after setup), TCP and UDP 53, UDP 123, TCP and UDP 7844 (Cloudflare Tunnel). Every other port is closed, so production's SSH (22) and database (5432) are unreachable |
| Production's public address | Refused on every port by the server itself: `cloud-init.yaml` loads an nftables rule that rejects all traffic to production's origin address, supplied by the operator from the protected record, never written in this repository (the Cloud Firewall can only allow, not refuse one destination, and its outbound 443 is open to any address). IPv6 stays off, so there is no second path. Checked in step C6 |
| Public access | A Cloudflare Tunnel: the server dials out to Cloudflare, so it has no public web port. `staging.kalillac.ai` reaches it only through Cloudflare Access |
| Login | A new SSH key made only for this server. Never the production key |
| Encryption | Two LUKS2 volumes on loop files on the droplet's own disk: `/srv/kalillac-rehearsal` (20 GiB) and `/var/lib/postgresql` (10 GiB). The release tooling's volume check accepts a crypt device on a loop file. The operator types the passphrase, and it is stored nowhere. No swap, which the check accepts. No paid Block Storage |
| Data | Synthetic only. No production secret, file, database or customer record ever reaches it |

The tunnel replaces section 3 of `deploy/staging/CLOUDFLARE-ACCESS.md` (an origin firewall that admits only
Cloudflare, with Authenticated Origin Pulls). With no public web port at all, nothing can reach the origin around
Cloudflare. Sections 1, 2 and 4 of that file apply unchanged.

## 2. Cost and maximum duration ($5 budget, everything included)

| Item | Cost |
| --- | --- |
| Droplet, planned 48 hours | $1.71 |
| Droplet, **hard deadline 96 hours** after creation | $3.43 at most |
| VPC, Cloud Firewall, droplet monitoring, the 4 TB of included transfer | $0 |
| Cloudflare Zero Trust (free plan, up to 50 users), Tunnel, Access, DNS | $0 |
| Stripe test mode | $0 |
| Resend: a few test emails on the existing plan | $0 |
| AI providers: capped by Kalillac's own Financial Safeguards on staging | $0.50 at most |
| **Worst case** | **$3.93 plus any sales tax** |

The $5 budget would allow about 126 hours ($4.50 of droplet time, after the $0.50 AI cap). The 96-hour deadline
leaves about $0.57 for tax. The droplet bills while it exists, **even powered off**: only destroying it stops the
charge. Nothing else here bills by the hour. Never enable droplet backups or snapshots, Block Storage, a reserved
IP or a load balancer: each would add cost and outlive the droplet.

## 3. Spending controls: hard limits and notifications

| Control | Kind | Use here |
| --- | --- | --- |
| Kalillac Financial Safeguards and provider attempt ceilings (application settings) | **Hard**: checked before every provider call, and refusing when unknown (fail closed) | Day and month global limits $0.50, per request $0.05. This is the control relied on |
| OpenAI project "Enforce a hard limit" | **Hard according to OpenAI's documentation** (429 `project_spend_limit_exceeded`). Community reports say it was not always honoured, so it is a second line, not the first | A staging-only project, hard limit $1 |
| OpenAI project budget or spend alert without enforcement | Notification only | Optional |
| OpenAI prepaid balance with auto-recharge off | Hard, but **organization-wide**: it would also stop production | Do not use as a staging control |
| Brave Search API monthly usage limit | **Hard** dollar cap (the amount you enter plus the plan's free monthly credit). An empty field means uncapped | Set it, or use simulated search on staging |
| Tavily pay-as-you-go limit | **Hard** (error 433 above the limit). Plan credits stop when used up unless pay-as-you-go is on | Pay-as-you-go off, or limit $0 |
| Resend plan sending quota | Hard (the plan's send limit). No money at risk at this volume | No change |
| DigitalOcean spend alert | **Notification only**: DigitalOcean has no hard spending cap | Monthly budget $5, alerts at 50%, 80% and 100%. The real control is the destroy deadline |
| Stripe test mode | No money moves | |

Confirm each provider's limit page on the day: these terms change, and the classification above is from their
documentation as of 2026-12-06.

## 4. The execution sequence

### Phase A: before any spending (no server exists)

* **A1, engineering:** freeze the release to rehearse (`$V`). A rehearsal is evidence for the exact `$V` only, so
  integrating later would mean paying for a second rehearsal.
  * Every tagged acceptance (`accepted/phase3e` to `accepted/phase4c3`, `5603b6a`) is already contained in the
    accepted deploy tooling `3e5231ab`.
  * The Settings release `a152332` and the Spaces chain (`a062da8` to `ebb5c9c`) are not accepted and stay out.
  * The homepage `7719b4e` (owner approval recorded 2026-12-03, no tag) is not contained. Its branch also carries
    unaccepted backend, key-management and migration changes, so it can never be merged as it stands. Only its
    `site/src` changes (3 files) could be brought over.
  * **Owner decision:**
    * without the homepage, `$V` is `3e5231ab` and A1 needs no new verification;
    * with it, a frontend-only integration commit is needed first, verified at its own SHA (an authorized hosted
      run).

  Then, off the server:
  `package.sh` for `$V`, and the web root built from `$V`'s `site/` (`npm ci && npm run build`, then
  `deploy/staging/build_webroot.py`), with sha256 sums of both.
* **A2, owner, Stripe test mode:** section 5 below. **Done 2026-12-06** (the outcome column there); the object ids
  are in the operator's private execution record, not in this repository.
* **A3, owner, Cloudflare:** **done 2026-12-06** (before any spending). The zone had no `staging` record and no
  wildcard; the Access applications were created before the tunnel, so the name never existed unprotected; the
  tunnel route leaves Access JWT validation off (Stripe's bypassed deliveries carry no Access token); the service
  token lasts 7 days and its secret is in the owner's password manager only.
  * turn on Zero Trust (free plan);
  * create a tunnel `kalillac-staging-temp`, with public hostname `staging.kalillac.ai` to `http://127.0.0.1:8080`
    (keep its token for step C4; do not run it yet);
  * the two Access applications and the Service Auth token from `CLOUDFLARE-ACCESS.md` section 1.
* **A4, owner, Resend:** reuse the verified domain `mail.kalillac.ai` and the sender `accounts@mail.kalillac.ai`.
  **Done 2026-12-06:** the domain is verified; the existing staging key was left untouched (whether production uses it is
  unknown), and a new dedicated key was made for this rehearsal, to be deleted in phase F.
  * Confirm the domain still shows **Verified**.
  * Confirm the existing staging key has **Sending access**, is restricted to `mail.kalillac.ai`, is not used by
    production, and is stored where you can retrieve it.
  * Create a new key only if one of those fails.
* **A5, owner, AI keys:** staging-only keys with the limits in section 3, or the decision to run staging with
  simulated search.
* **A6, owner:** two mailboxes the operator can read (customers A and B) and one address that is never verified.
* **A7, operator:**
  * a new SSH key for this server;
  * the staging recovery signing key and backup keys, generated on the server in step C2, never production's;
  * this kit filled in for `$V`.
* **A8, owner:** written authorization of the spending (at most $5), Stripe test mode, the email provider and the
  staging AI keys. Set the DigitalOcean spend alert.

### Phase B: provision (the meter starts; record the time; the deadline is 96 hours later)

1. In DigitalOcean, a new project `kalillac-staging-temp`, a new VPC, and the Cloud Firewall from section 1.
2. The droplet from section 1, with `cloud-init.yaml` as user data (its `<PRODUCTION_ORIGIN_IPV4>` replaced from the
   protected operator record first), the new SSH key, monitoring on, backups off,
   **IPv6 off**, in the new VPC only, tag `kalillac-staging-temp`. Log in with `ssh -o IdentitiesOnly=yes -i <new key>`
   and never with agent forwarding (`-A`): production's key must never be offered to this server.
3. Log in, `cloud-init status --wait`, then remove the outbound TCP 80 rule once packages are installed.

### Phase C: build (`STAGING_REHEARSAL.md` sections 1 to 3)

* **C1:** the two LUKS2 volumes:
  * `fallocate -l 20G /var/lib/kalillac-srv.img`;
  * `cryptsetup luksFormat --type luks2 …`;
  * `cryptsetup open …`;
  * `mkfs.ext4`;
  * mount at `/srv/kalillac-rehearsal`;
  * the same at 10G for `/var/lib/postgresql`, before any cluster exists.
* **C2:** users, the `16/rehearsal` cluster on 5432, roles, the previous release, keys (section 3, steps 1 to 4).
* **C3:** upload the `$V` package and web root from step A1 and check their sha256 sums. Install
  `nginx-staging.conf`.
* **C4:** install `cloudflared` with the commands the tunnel's page shows for Ubuntu 24.04, but give it the tunnel
  token from a root-only file, never on its command line:
  `sudo bash install-credential.sh tunnel-token /etc/cloudflared/tunnel-token`.
* **C5:** complete `/etc/kalillac-rehearsal/staging.env` from `staging.env.draft`. The operator types each secret
  into its root-only file at the terminal with `install-credential.sh` (a hidden prompt; the value is format-checked,
  never echoed, never in argv, the shell history or a log; root:root 0600; an existing file is refused), one kind
  at a time: `edge-access`, `stripe-key`, `stripe-webhook` (revealed in the Dashboard at that moment),
  `provider-keys` (OpenAI, Brave, Tavily, Resend). The owner reads each value from the password manager or the
  provider's page; nothing passes through chat, email, a file on another machine or the clipboard history.
* **C6:** the isolation checks of section 3, step 6, and `bash check.sh`. Then prove production's public address is
  unreachable (each line must print `refused`; any `REACHABLE` stops the rehearsal until it is explained):

  ```
  nft list table inet staging_isolation                     # the reject rule and its counter; absent = stop
  origin=$(nft list table inet staging_isolation | grep -oE 'ip daddr [0-9.]+' | cut -d' ' -f3)
  [ -n "$origin" ] || echo "NO ISOLATION RULE (stop)"
  for port in 22 80 443 5432; do
    timeout 5 bash -c "exec 3<>/dev/tcp/$origin/$port" 2>/dev/null && echo "REACHABLE $port" || echo "refused $port"
  done
  ip -6 addr show scope global | grep -q inet6 && echo "IPv6 PRESENT (stop)" || echo "no IPv6"
  ```

  Record the output and the counter (it rises by one per refused attempt) in the evidence, with the address
  replaced by `<production origin>`: the evidence may be shared, the address is not.

### Phase D: the rehearsal (`STAGING_REHEARSAL.md` sections 4 to 6)

The migration, backup and configuration-change windows with their forced failures; then real password recovery
by email and Stripe billing in test mode (including the test-mode confirmation and the webhook rotation); then
recovery from a point through the restore handoff, with its deliberate halt and the payable-Checkout control.

### Phase E: preserve the evidence (before anything is revoked or destroyed)

1. Collect into `/srv/kalillac-rehearsal/evidence/` as `STAGING_REHEARSAL.md` section 7 lists. Search it for `sk_`,
   `whsec_`, `re_` and `password=`; nothing may match. Write `SHA256SUMS`.
2. Copy it to the operator's machine (`scp -r`), check `sha256sum -c` there, and keep a second copy. Only then
   continue.

### Phase F: revoke the temporary credentials

* **Cloudflare:**
  * revoke the Service Auth token and remove its policy;
  * delete the tunnel and its `staging.kalillac.ai` DNS record;
  * remove the two Access applications, or keep them disabled for the next staging.
* **Stripe (test mode):**
  * delete the staging webhook endpoint;
  * delete the restricted key `kalillac-staging-temp`, so the copy that was on the server is dead (no shared key
    was ever installed there, so none needs rolling).
* **Resend:** delete the staging key created for this rehearsal (2026-12-06); keep the older `kalillac-staging-email`.
* **AI providers:** delete the staging keys or projects.

### Phase G: destroy everything (before the deadline)

1. Destroy the droplet, then the Cloud Firewall, the VPC, the `kalillac-staging-temp` project and the SSH key in
   the DigitalOcean account.
2. Confirm the account lists no resource tagged `kalillac-staging-temp`, and that production's droplet is untouched.
3. Record the destroy time and the final charge from the billing page in the evidence record.

## 5. Stripe: what the October 4 to 5 sandbox run gives us

The sandbox lifecycle at `bf0d0f65` (checkpoint preserved in this repository) ran Checkout, signed webhooks, the
Free-to-Premium upgrade, the Customer Portal, renewal, scheduled and immediate cancellation, and deletion against
a $1 monthly test Price. Its webhook URL ended in `/api/billing/stripe/webhook-staging`. That path never existed in
the application, which has only ever served `/api/billing/stripe/webhook`, so it was a path mapping on the server of
that time (most likely the earlier V31 staging on the production droplet's port 8002).

| Stripe object | Decision | Why | Outcome (2026-12-06) |
| --- | --- | --- | --- |
| The sandbox account itself | **Reuse** | Test mode costs nothing and keeps the history | Reused |
| The Premium product | **Reuse** | Name and description can be updated in place | Reused, unchanged (named as a staging test product; renaming is optional) |
| The $1 monthly Price | **Keep, archive** | Prices cannot change amount. Archived, it cannot start a new Checkout, and staging does not list it in `KALILLAC_STRIPE_ALLOWED_PRICE_IDS` | Archived, after checking: no subscription, payment link or pricing table used it, and the portal does not offer it |
| A $14.99 monthly Price | **New, required** | The approved price. Set it as the product's default and as `KALILLAC_STRIPE_PRICE_ID` and the only allowed Price | Created (USD, monthly) and set as the default |
| Customer Portal configuration | **Reuse, check** | Cancellation and payment-method updates allowed. If plan switching lists products, it must not offer the $1 Price. The return link is set per session by the application | Unchanged: cancel at period end, payment-method updates, no plan switching |
| Test subscriptions left from October | **Check, cancel if any remain** | Renewals would send events about customers staging does not know | None exist (no subscription and no test clock in the sandbox) |
| The `/webhook-staging` endpoint | **Disable before the rehearsal** (keep it for history) | Wrong path for the new Nginx and Access rules, an older event list, and its signing secret may still sit on the production server | Disabled, kept. Its URL is on the former domain `kalillac.com`, so leaving it enabled would have sent rehearsal events toward that host |
| A webhook endpoint at `https://staging.kalillac.ai/api/billing/stripe/webhook` | **New, required** | The 16 events in `docs/STRIPE_TEST_MODE_SETUP.md` section 1, including refunds, disputes and expired Checkouts that October did not cover. Its own signing secret exists nowhere else | Created: API version `2026-11-18.endive` (the endive line of the SDK's pinned `2026-09-30.endive`; monthly releases are backward-compatible), snapshot payloads, 16 events. Its secret is not yet revealed |
| Test secret key (`sk_test_`) | **Reuse** only if it is in your own secret store and was never installed on the production droplet. **Otherwise roll it** | Staging credentials must be isolated. Rolling a test key costs nothing | Neither: the sandbox offers no new standard key, and rolling would change a shared key. A new **restricted** test key made only for staging, with the permissions in `docs/STRIPE_TEST_MODE_SETUP.md` section 1; revoke it in phase F. Existing keys unchanged |

What October does not cover, and the rehearsal therefore must:
* the billing code since `bf0d0f65` (the closure guard, reconciliation gates, customer-wide closure checks,
  refunds and disputes);
* Stripe's own test-mode confirmation of the key;
* systemd-only credential loading;
* the webhook rotation;
* the Access bypass limited to Stripe's addresses;
* the payable-Checkout recovery refusal.

October's run is evidence for `bf0d0f65` only. Production billing later needs its own **live-mode** product,
Price, portal and endpoint: test objects do not carry over.

## 6. Minimum owner actions, in order

1. Decide whether the approved homepage `7719b4e` is in the rehearsed release (A1). Without it, the release is the
   accepted `3e5231ab` and nothing waits.
2. ~~Stripe test mode: create the $14.99 Price; archive the $1 Price; cancel any leftover test subscriptions; check
   the portal; disable the `/webhook-staging` endpoint; add the new endpoint; decide whether to reuse or roll the
   test key.~~ Done 2026-12-06 (section 5).
3. ~~Cloudflare: Zero Trust on, the tunnel, two Access applications, the Service Auth token.~~ Done 2026-12-06.
4. ~~Resend: confirm the domain and the staging key (no new key unless a check fails).~~ Done 2026-12-06.
5. AI keys: staging-only, with the hard limits in section 3.
6. Name the two test mailboxes and the never-verified address.
7. Authorize: spending of at most $5, Stripe test mode, email and AI use. Set the DigitalOcean spend alert.
8. During the rehearsal: type each secret into its file when the operator asks (never in chat), and write the
   two attestation lines the tools print.
9. After the evidence is copied: approve revocation and destruction (phases F and G).
