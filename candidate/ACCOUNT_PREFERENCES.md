# Account preferences (Phase 4C.3)

Two account-wide preferences that follow the customer to every signed-in device:

* **Default reasoning.** The mode a new chat conversation starts with: Quick, Balanced or Deep, or none (the
  deployment's default, today's behaviour).
* **Response length.** Concise, Standard or Detailed. Standard is today's behaviour exactly.

Neither is a limit, and neither grants anything:
* every chat request is still checked against the account's entitlement, as before;
* a mode the account may not use is never sent by the chat and is refused by the server;
* a response length never changes a token budget, a route, a tool, a search or a safety rule.

Appearance stays browser-local, as decided in Phase 4C.1. There are no custom instructions.

## Where it lives

| Piece | What it does |
|---|---|
| `kalillac.account_profiles` (migration `0029_account_preferences`) | Two columns on the account's own personalization row. `reasoning_mode`: `NULL` or `quick`/`balanced`/`deep`. `response_length`: `NOT NULL DEFAULT 'standard'`, one of `concise`/`standard`/`detailed`. Both are checked by the database. |
| `kalillac_db/repositories/profiles.py` | `read_preferences`, `read_preferences_if_present` (a catalog check, so a database below 0029 still reads), and `save_preferences` (one upsert keyed by the account). |
| `kalillac_accounts/profile.py` | `ProfileAccess.save_preferences`: the name change's authorization, plus a per-account limit (30 saves per 10 minutes). |
| `kalillac_accounts/router.py` | `GET /api/account/me` adds `"preferences"` beside `"user"`, in the same single authorized read, so the `user` key set is unchanged. `PUT /api/account/preferences`. |
| `kalillac_accounts/request_guard.py` | `PUT /api/account/preferences` is in the unsafe-request inventory: an exact `Origin` is required before any authentication, as for every account mutation. |
| `kalillac_routing/response_length.py` | Validation, the request-scoped value, and the guidance text. |
| `app_fastapi_candidate.py` | `/api/chat` and Space sends accept `response_length`. The guidance is added at the three answer-writing calls. The preference route is given the chat's own rule for which reasoning modes an account may use. |
| `kalillac_spaces/` | `response_length` in the send schema. It is in the idempotency fingerprint only when sent, so existing fingerprints are unchanged. |
| `site/src/account/` | Personalization's Default reasoning and Response length cards; the API client. |
| `frontend/app.js` | Reads the preferences from the account answer. The picker starts with the account's mode; Concise or Detailed is sent with each message. |

## The route

`PUT /api/account/preferences` takes a JSON object with **either or both** of:
* `"reasoning_mode"`: `null`, `"quick"`, `"balanced"` or `"deep"`;
* `"response_length"`: `"concise"`, `"standard"` or `"detailed"`.

It answers `{"preferences": {"reasoning_mode": …, "response_length": …}}`, with `Cache-Control: no-store`.

* **The request.**
  * Same checks as every account mutation: the exact `Origin` (the guard), `application/json` (`415 json_required`), a bounded body, and duplicate or unknown keys refused (`400 invalid_body`, including `{}`).
  * The account is the session's own. A query or any id in the body is ignored or refused; nothing in a request can name another account.
* **Values.** Anything outside the lists above is `422 invalid_response_length` / `422 invalid_reasoning_mode`.
* **Entitlement.** A mode is accepted only if the chat would let this account use it now: the same rule as `/api/chat` and `/api/chat/reasoning-modes` (paid modes only with the V1-verified paid entitlement).
  * Otherwise: `403 reasoning_mode_not_allowed`.
  * With reasoning modes off: `409 reasoning_modes_unavailable`.
  * A combined body with a refused mode saves nothing.
* **Account binding.** The expected-account contract applies (`X-Kalillac-Account`): another account, `anonymous` or an unreadable header gets `409 account_changed`, and nothing is saved.
* **Sessions.**
  * `401 not_authenticated` without a live session.
  * In V1 mode, V1-01's authorization refuses an ended, revoked, quarantined or deletion-requested session.
* **Rate limit.** `429 too_many_operations` with `Retry-After`.
* **No-op.** Saving the values already stored writes nothing.
* **Missing profile row.** An account without one gets a row named with a generated name, as at a sign-in.

## The chat

* **Where the preferences come from.** The chat reads them from the `GET /api/account/me` answer it already makes first (Phase 4C.2): no new request. They are kept in the page's memory, only for the account that answer named.
* **Default reasoning.**
  * When the server lists the account's saved mode as allowed, the picker starts with it.
  * A saved mode the account may no longer use (Premium ended) is never selected. The picker starts with the deployment's default, and the note says why ("Deep reasoning is part of Kalillac Premium. Your message will use …").
  * Choosing another mode in the picker applies to that conversation's messages only; it never saves.
  * Every genuinely new conversation starts with the default again (Phase 4C.3 acceptance correction): New conversation (the recovery action, and the Space bar's), End & erase, leaving a Space, and the Spaces list's new conversation (created, or an empty one reused if the server still holds no message in it). Opening an existing conversation keeps the selection, as before.
  * Once a mode has been chosen in a conversation, or a message sent in it, nothing the account answers changes that conversation's mode: a message in flight keeps the mode it was sent with, and a late account answer never overrides a choice. Until then, a current answer for the same account brings its latest default (it may have been changed on another device).
  * With no saved mode (Kalillac's default), and for a visitor, the selection carries over to a new conversation, as before Phase 4C.3. The default is only ever read for the account the latest answer named; another account's answer replaces the page.
  * The page's allowed modes are asked once per page: a plan that ends while the page is open is still enforced by the server (`reasoning_mode_not_allowed`), and the next page load falls back as above.
* **Response length.**
  * Concise or Detailed is sent as `response_length` with each temporary-chat message and each Space send.
  * Standard and visitors send nothing, so their requests are byte-for-byte what they were.
  * A Space send fixes the value at its first attempt, so a retry with the same idempotency key is the same request.
* **Plan and menu.** The account menu (with "Plan & billing" → `/account/billing`) and the footer's plan now follow the account answer, with or without Spaces. The Spaces answer no longer asks for the plan a second time.

## The guidance (what Concise and Detailed change)

One block is appended to the instructions of the calls that write the customer's answer:
* the general answer, except a code continuation;
* the web-search answer;
* the native-tool answer rounds, except an explanation continuation.

Code repair, continuations, classification, query writing and the file assistant are unchanged. The block says:
* the preference is a presentation preference, not a limit;
* the customer's own instructions in the message take precedence (more or less detail, a complete document, full code, a format);
* it never overrides safety and privacy requirements, tool rules, factual accuracy or the completeness the request needs: code, documents, data, tables and step-by-step instructions are always given in full.

The chat pipeline never reads a profile: the value arrives with the request, from the signed-in customer's own page.
A profile, a display name or a preference is therefore never read by anything that builds a prompt. The source
rule in `test_account_profiles.py` keeps that true.

## Deployment order and rollback

1. Stop the application. Back up the database (a cold, consistent copy) together with the running release.
2. As the deployment's migration login, run `alembic upgrade 0029_account_preferences`.
   * It is additive: two columns and two check constraints.
   * Every existing row gets `NULL` and `'standard'` (today's behaviour). No other row changes.
   * There is no new table, grant, trigger or function, so the V1 catalog and the registration role's exact privileges are unchanged.
   * PostgreSQL 11+ rewrites no rows for a constant default.
3. Start the new release. The operator transition's release head is now `0029_account_preferences`.

**Before migrating.** A release with this code on a database still at 0028 keeps working: `/me` reports no `preferences`, and the page shows no preference controls. Saving would fail with `503 account_unavailable`, but the page offers no control there.

**Rollback.** `alembic downgrade 0028_account_profiles` drops both columns. It is **not lossless**: every customer's choices are discarded, and display names stay. A lossless rollback needs the backup from step 1, restored with the previous release.
