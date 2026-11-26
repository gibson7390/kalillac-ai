# Account profiles: display names (Phase 4C.2)

A signed-in Kalillac customer, Free or Premium, has a **display name**: how Kalillac greets them ("Hey there,
FoxTrout!") on the account overview and above the empty chat workspace. Every account receives a generated name
automatically; the customer can replace it with a name of their own, or ask for another generated one, under
**Update your profile** on the account overview.

A display name is **not public**: the interface shows it only to the signed-in account it belongs to. It is
stored in the account database like the account's email address, so it is within authorized operational access
and database backups; nothing here claims otherwise. It is **not** an account identifier, a sign-in credential or an
authorization authority, it is never used to find an account, and it is **not unique**: two accounts may share a
name, as two people may. There are no public profiles, no profile discovery, no avatars and no social features.

## Where it lives

| Piece | What it does |
|---|---|
| `kalillac.account_profiles` (migration `0028_account_profiles`) | One row per account: `user_id` (primary key, foreign key to `users` with `ON DELETE CASCADE`), `display_name` (1 to 32 characters, checked by the database), `created_at`, `updated_at`. Since `0029_account_preferences` (Phase 4C.3) it also holds the account's preferences: see `ACCOUNT_PREFERENCES.md`. |
| `kalillac_accounts/profile_names.py` | The curated generator and the authoritative validation. |
| `kalillac_accounts/profile.py` | Authorized reads and writes of the session's own profile; the per-account limiter. |
| `kalillac_db/repositories/profiles.py` | The three statements: read, assign if absent, save. |
| `kalillac_accounts/router.py` | `GET /api/account/me` gains `display_name`; `PUT /api/account/profile`; `GET /api/account/profile/suggestion`. |
| `site/src/account/` | The greeting on the identity card, Update your profile (a modal dialog), the API client. |
| `frontend/app.js`, `index.html`, `app.css` | The greeting above the empty chat workspace. |

### Why a separate table, not a `users` column

`users` carries identity and the V1 account-security state. Its grants are pinned exactly (V1-02E's final runtime
grants, `v1_final_grants.py`, and `registration_startup.effective_privileges`), and the V1 classifier refuses any
new trigger or function in the schema. A plain table with its own grants changes none of that: the V1 catalog, the
registration role's exact privileges and the operator transition all accept the new head unchanged
(`test_account_profiles_postgres.py`, `test_v1_transition_postgres.py`).

### When an account receives its name

* **Accounts that existed before 0028**: the migration names every one of them, in its own transaction.
* **Every account since**, however it registered: at its first sign-in. Once `POST /api/account/login` has a
  session (from the V1 issuance authority, or the legacy path), it names the account in its own transaction under
  that new session's authorization, by `INSERT ... ON CONFLICT DO NOTHING`. Registration itself is unchanged: the
  registration authority (role A) may write nothing but identity, and that boundary is checked at startup, so it
  is not given rights on a new table. If naming fails, the sign-in still succeeds, and the next sign-in names it.
* **`GET /api/account/me` never writes.** It reads the name inside its one existing authorized read (V1-01's
  contract: exactly one authorized read, SELECT only), and answers `null` for an account without one.

Once stored, a name is never regenerated: sign-in only fills in a missing name; refresh and session renewal only
read it.

## Generation

Two words from curated lists, joined without a space: a descriptive word (169 words: Lunar, Arctic, Copper...) and
an animal (150: Wolf, Falcon, Otter...), as in the owner-approved examples FoxTrout, LunarWolf, ArcticFalcon,
SilverOtter, NovaRaven, MidnightHawk, CopperBear and QuantumFox. 25,350 combinations, at most 18 characters, no
numeric suffix. Each word is chosen with the operating system's cryptographic generator (`secrets.choice`); the
generator takes no input about the customer (no email, IP address, device or account fact) and calls no AI
provider or other service. Every word was reviewed alone, and the tests check all 25,350 combinations for an
offensive fragment formed across the join (which removed, for example, Alpine + Grouse and Sierra + Penguin).

## Validation (server-side, authoritative)

After Unicode NFC normalization, trimming, and collapsing runs of spaces:

* **Length**: 1 to 32 characters (code points). Values over 256 characters are refused before any other work.
* **Characters**: letters and combining marks of any script, decimal digits, the space, and four joining marks:
  hyphen-minus `-`, apostrophe (`'` or `’`), full stop `.` and underscore `_`. The zero-width joiner and non-joiner
  only between two letters or marks (Persian and Indic names need them).
* **Shape**: at least one letter; the first character a letter or digit; the last not a hyphen, apostrophe or
  underscore; no two joining marks or spaces in a row (except a full stop and a space, "Dr. Rivera"); at most four
  combining marks in a row.
* **Refused**: control and format characters (bidirectional overrides, isolates and marks among them), symbols,
  emoji, and every markup character (`<`, `>`, `&`, `"`).

Error codes (`{"error": code}`, HTTP 422): `display_name_required`, `display_name_length`,
`display_name_characters`. The interface mirrors the rule to explain a problem sooner; the server decides.

Rendering: always as text (React text nodes; `textContent` in the chat), inside `<bdi>` so a right-to-left name
cannot reorder the greeting around it. The chat additionally refuses to show any name containing a control,
direction-override or markup character, even though the server never stores one.

## The HTTP contract

| Route | Request | Answers |
|---|---|---|
| `GET /api/account/me` | the session cookie | as before, plus `user.display_name` (a string, or `null` when it cannot be had) |
| `PUT /api/account/profile` | exactly `{"display_name": <text>}`, JSON, at most 4 KB | `200 {"profile": {"display_name": <stored>}}`; `400 invalid_body` / `invalid_json`, `413`, `415`, `422` (above), `401 not_authenticated`, `403` (V1: an unavailable or unverified account), `429 too_many_operations` with `Retry-After`, `503 account_unavailable` |
| `GET /api/account/profile/suggestion` | the session cookie | `200 {"suggestion": <generated, different from the current name>}`; nothing is stored |

* The account is always the session's own: no route takes an account id from a body, query or path.
* `PUT` is in the unsafe-request guard's inventory: one exact `Origin` equal to `KALILLAC_SITE_ORIGIN`, no query
  string, before any other work. Only the name can change; any other field is `400 invalid_body`.
* V1 mode: each write runs in one READ COMMITTED transaction that resolves the session's exact original binding
  and authorizes it (`authorize_original_identity`, which locks the account row), then writes. A session that was
  signed out, revoked, expired or ended by a quarantine, a password change or a deletion request cannot read or
  change a name, and a save racing sign-out-everywhere either commits before it or is refused. Legacy mode: the
  signed-in-user lookup and the account lock.
* Abuse: at most 10 saves and 60 suggestions per account in any 10 minutes (in this process, as the sign-in limiter;
  the application runs one worker). Saving the name an account already has writes nothing.
* `/me` checks the table exists (a catalog lookup) before reading, so a database below 0028 answers `null`; the
  page then greets neutrally ("Hey there!").

## Privacy

* Not public, not absolute: no page, route or profile shows one account's name to anyone else, and no route
  can name another account. The stored name is account data in the account database, available to authorized
  operations and included in database backups, like the email address.
* The profile dialog says exactly this much: "Your display name isn’t public. Kalillac uses it to greet you. It
  isn’t used to sign in, and a real name is optional."
* Stored: the display name and two timestamps. Nothing else is collected: no real name is required, and there are
  no birthday, address, phone, demographic or other profile fields.
* Not stored in the browser: the name lives in page memory only (no cookie, localStorage, sessionStorage or
  IndexedDB). The approved appearance preference is unchanged.
* Never sent to OpenAI, Brave or Tavily: no module that builds a prompt or calls a provider can read a profile
  (`test_only_the_account_routes_read_or_write_a_profile`), and the chat never sends it (the greeting is never part
  of a message).
* Never logged: a failure prints one fixed line, `ACCOUNT_PROFILE_UNAVAILABLE`, with no name, email or account id.
* No new cookies, tracking, fingerprinting, analytics or third-party request.

## Lifecycle

The profile follows the account's established lifecycle. A deletion request (V1-02D) marks the account and ends its
sessions; nothing in the application erases account rows yet (erasure is a later checkpoint), so a profile, like
the email address and every other account row, remains until then. When an account row is deleted, its profile is
deleted with it by the foreign key's cascade (`test_the_database_refuses_an_empty_or_overlong_name_and_cascades_with_its_account`).
Kalillac does not claim complete physical deletion: database backups and storage-level remnants are outside this
feature, as for every other account table.

Inactive, quarantined and deletion-requested accounts received a name from the migration like every other account;
a name changes nothing about an account's state, and it is never shown while the account cannot sign in.

## Deployment order and rollback

1. Stop the application. Back up the database (a cold, consistent copy) together with the running release.
2. `alembic upgrade 0028_account_profiles` as the deployment's migration login. Additive: one new table and its
   grants; every existing account named; no other row changes (the 8060 rollout compares every table's row digest).
3. Start the new release. The V1 activation binding (`KALILLAC_RELEASE_SHA`) is unchanged; the operator transition's
   release head was `0028_account_profiles` (now `0029_account_preferences`: `ACCOUNT_PREFERENCES.md`).

A release with this code on a database still at 0027 keeps working, without names: `/me` answers `display_name:
null` and saving answers `503 account_unavailable`.

**Rollback.** `alembic downgrade 0027_space_files` drops the table: it is **not lossless**. Every display name,
including every name a customer chose, is discarded; upgrading again names every account afresh with new generated
names, and a customer's choice cannot be recovered from the schema. Nothing else changes in either direction
(`test_the_rollback_discards_every_name_and_nothing_else`). A lossless rollback is the database backup from step 1,
restored with the previous release.

## Privacy Policy: factual changes this feature needs

The full commercial policy revision is a later assignment; these are the facts it must state. The current Privacy
page predates accounts: it says "Kalillac does not ask for your name, email address, phone number, or account
details", and it has no section on accounts at all.

* An account stores a **display name**: generated automatically from a fixed word list (not from anything about
  the customer), or one the customer chooses; a real name is optional.
* Its only use is greeting the signed-in customer; it is not public (no other customer can see it), and like
  other account data it is stored in the account database, within authorized operational access and backups.
* It is not sent to OpenAI, Brave, Tavily or any other provider, not used in prompts, and not written to logs.
* It is kept until the customer changes it or the account is deleted (retention table: "Display name: in the
  account database; until changed or the account is deleted").
* It is not stored in the browser (the "Browser storage" section can say so alongside the appearance preference).
