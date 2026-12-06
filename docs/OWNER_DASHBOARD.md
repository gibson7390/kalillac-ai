# Owner dashboard

The smallest private dashboard the owner needs to run the service day to day. It sits beside the Stripe
Dashboard, which stays the authority for charges, refunds, disputes and payouts.

## What it is

Three static files in `candidate/kalillac_admin/dashboard/` (`index.html`, `app.js`, `app.css`), served by
the owner administration server (`tools/owner_admin_server.py`, `docs/OWNER_ADMIN_API.md`) at
`/admin/dashboard`. The files hold no data. Every figure comes from the token-protected `/admin/v1` JSON
routes, which the page calls with the token the owner types.

* **Tokens.** The admin token and the optional monitoring (ops) token are typed into the page and kept in
  memory only: never in storage, cookies or the URL. Closing the tab or pressing *Forget tokens* drops them.
* **Policy.** `default-src 'none'; script-src 'self'; style-src 'self'; connect-src 'self'` with no inline
  script or style, `frame-ancestors 'none'`, `no-store`, `no-referrer`. Values are written as text, never as
  markup. Tests: `candidate/tests/test_owner_admin.py` (dashboard section).
* **Privacy.** The administration login cannot read conversations, messages, Spaces, uploads or
  instructions (`docs/OWNER_ADMIN_API.md`, database privilege boundary). The dashboard shows no password,
  authentication secret, API key or token. Only the single-account view shows an email address.

## What it shows

| Panel | Source |
| --- | --- |
| Revenue, provider cost and margin (**estimate**) | `GET /admin/v1/revenue` |
| Customers, usage and support counts | `GET /admin/v1/overview` |
| Subscriptions | `GET /admin/v1/subscriptions/summary` |
| Financial limits, ledger, latches, account exposure | `GET /admin/v1/finance` |
| Emergency spending hold, with *Pause* and *Resume* (confirmed, audited, revision-checked). The panel shows what the control has established, each fact on its own: protection disabled, hold requested (and whether anything enforces it), new admissions blocked, operations admitted before the hold still outstanding, or unknown. Protection is the serving application's own published evidence (release, deployment, time), never this server's configuration; without current evidence (the ops token, ops metrics on, `ops_check` every 15 minutes) it is unknown. Provider attempt ceilings are a separate row, never the hold. It never says that all spending stopped. | `GET/POST /admin/v1/spending-hold` (`control`) |
| Anomalies | `GET /admin/v1/anomalies` |
| Billing cases needing review; unresolved support requests | `GET /admin/v1/billing-cases`, `/support-requests` |
| System health, active incidents, backups, recovery readiness, encryption at rest, release | `GET /admin/v1/operations/*` (the monitoring API, with the ops token) |
| One account | `GET /admin/v1/accounts/{id}` |

Other actions (reconcile, cancel, closure, case and support transitions, notes) stay on the JSON API, as
`docs/OWNER_ADMIN_API.md` lists them.

Operational statuses are shown exactly as the monitoring report states them. The dashboard infers nothing:
a backup is shown as verified only when the recovery ledger holds verifier evidence for it
(`kalillac_ops.recovery_status`), and volumes as encrypted only when `deploy/release/volumecheck.py` proved
it on this host (`encryption` component). Volume encryption protects the disks at rest; it is not
per-customer record encryption (`docs/LAUNCH_ENCRYPTION_BOUNDARY.md`).

## Reaching it

The admin server binds `127.0.0.1:8070`. From the owner's computer:

```
ssh -N -L 8070:127.0.0.1:8070 <owner>@<server>
```

then open `http://127.0.0.1:8070/admin/dashboard`. Do not expose the port publicly.

Settings (owner decisions): `KALILLAC_ADMIN_PLAN_PRICE_USD` for the revenue estimate and
`KALILLAC_ADMIN_OPS_URL=http://127.0.0.1:8071` for the operations panels.

The service definition, its own user and database login, token creation and rotation:
`deploy/admin/README.md`. The owner's staging acceptance, including which figures are actual, projected or
estimated: `docs/OWNER_DASHBOARD_ACCEPTANCE.md`.
