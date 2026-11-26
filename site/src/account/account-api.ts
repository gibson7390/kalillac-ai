/* Same-origin client for the account, recovery, verification, entitlement and
   billing HTTP contracts (candidate/kalillac_accounts and kalillac_billing).

   Every request goes to a fixed relative /api/account path with the browser's
   own same-origin cookie, asks for no caching, and sends JSON only where the
   contract requires a body. Responses are reduced to typed results: raw server
   text is never returned to the interface, and nothing here logs, stores or
   forwards a password, token or session value. */

import { announceAuthChange } from '@/auth-signal';

export type ApiError = {
  ok: false;
  /* The HTTP status, or 0 when the request never completed. */
  status: number;
  /* The contract's error code when the response carried one. */
  code: string | null;
  /* Seconds from Retry-After on a 429, when present and sane. */
  retryAfter: number | null;
};

export type ApiResult<T> = { ok: true; status: number; data: T } | ApiError;

export type AccountUser = {
  /* The account's id as the server named it (GET /me), or null if it named none. The account pages send it back
     with every request made for this account (X-Kalillac-Account), and the server refuses a request whose session
     belongs to another account (409 account_changed). Compared, never shown. */
  id: string | null;
  email: string;
  created_at: string;
  /* Present only while email verification is enabled on the server. */
  email_verified?: boolean;
  /* How Kalillac greets the account (Phase 4C.2); null when the server could not say. Shown as text only. */
  display_name: string | null;
};

export type Entitlements = {
  tier: 'free' | 'paid';
};

/* The account's preferences (Phase 4C.3), as GET /me reports them beside the user (absent on a server without them).
   reasoningMode null: the deployment's default mode. Response length 'standard' is Kalillac's usual behaviour. */
export type ReasoningMode = 'quick' | 'balanced' | 'deep';
export type ResponseLength = 'concise' | 'standard' | 'detailed';
export type AccountPreferences = { reasoningMode: ReasoningMode | null; responseLength: ResponseLength };

export const REASONING_MODES: ReasoningMode[] = ['quick', 'balanced', 'deep'];
export const RESPONSE_LENGTHS: ResponseLength[] = ['concise', 'standard', 'detailed'];

function parsePreferences(value: unknown): AccountPreferences | null {
  if (!isRecord(value)) return null;
  const mode = value.reasoning_mode;
  const length = value.response_length;
  if (!(mode === null || REASONING_MODES.includes(mode as ReasoningMode))) return null;
  if (!RESPONSE_LENGTHS.includes(length as ResponseLength)) return null;
  return { reasoningMode: mode as ReasoningMode | null, responseLength: length as ResponseLength };
}

export type BillingStatus = {
  subscription_status: string | null;
  cancel_at_period_end: boolean;
  current_period_end: string | null;
  portal_available: boolean;
};

const MAX_RETRY_AFTER = 24 * 60 * 60;

function retryAfterSeconds(response: Response): number | null {
  const value = response.headers.get('Retry-After');
  if (!value || !/^\d{1,6}$/.test(value.trim())) return null;
  const seconds = Number(value.trim());
  return seconds > 0 && seconds <= MAX_RETRY_AFTER ? seconds : null;
}

/* A response body is valid JSON, not advertised as JSON at all (an HTML route
   fallback or proxy page), or advertised as JSON but malformed. The three
   are kept apart: only the first two can be told from each other by status. */
type Body = { kind: 'json'; value: unknown } | { kind: 'not-json' } | { kind: 'malformed' };

async function readBody(response: Response): Promise<Body> {
  const type = response.headers.get('Content-Type') ?? '';
  if (!type.toLowerCase().startsWith('application/json')) return { kind: 'not-json' };
  try {
    return { kind: 'json', value: await response.json() };
  } catch {
    return { kind: 'malformed' };
  }
}

function isRecord(value: unknown): value is Record<string, unknown> {
  return typeof value === 'object' && value !== null && !Array.isArray(value);
}

function errorCode(body: unknown): string | null {
  return isRecord(body) && typeof body.error === 'string' && /^[a-z_]{1,64}$/.test(body.error)
    ? body.error
    : null;
}

/* Account-request ownership (Phase 4C.2): a request made for one account names it, and the server answers it only
   for that account. Without a valid id nothing is sent: the request never goes out under an account it cannot name. */
export const ACCOUNT_HEADER = 'X-Kalillac-Account';
export const ACCOUNT_CHANGED = 'account_changed';
const ACCOUNT_ID = /^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/;

async function request(method: 'GET' | 'POST' | 'PUT' | 'DELETE', path: string, body?: Record<string, unknown>,
                       signal?: AbortSignal, account?: string): Promise<{ response: Response; json: unknown; body: Body } | ApiError> {
  if (account !== undefined && !ACCOUNT_ID.test(account)) return { ok: false, status: 0, code: null, retryAfter: null };
  const headers: Record<string, string> = { Accept: 'application/json' };
  if (account !== undefined) headers[ACCOUNT_HEADER] = account;
  const init: RequestInit = {
    method,
    credentials: 'same-origin',
    cache: 'no-store',
    redirect: 'error',
    headers,
  };
  // A caller that no longer wants the answer may abort it (an aborted request reads as a failed one).
  if (signal) init.signal = signal;
  if (body !== undefined) {
    headers['Content-Type'] = 'application/json';
    init.body = JSON.stringify(body);
  }
  let response: Response;
  try {
    response = await fetch(path, init);
  } catch {
    return { ok: false, status: 0, code: null, retryAfter: null };
  }
  const parsed = await readBody(response);
  // `json` is the parsed value, or undefined for any body that is not valid JSON.
  return { response, json: parsed.kind === 'json' ? parsed.value : undefined, body: parsed };
}

function failure(response: Response, json: unknown): ApiError {
  return {
    ok: false,
    status: response.status,
    code: errorCode(json),
    retryAfter: response.status === 429 || response.status === 503 ? retryAfterSeconds(response) : null,
  };
}

/* A request whose success is only the documented {"ok": true}. */
export async function acknowledge(method: 'POST', path: string, body?: Record<string, unknown>,
                           expected = 200, account?: string): Promise<ApiResult<null>> {
  const result = await request(method, path, body, undefined, account);
  if ('ok' in result) return result;
  const { response, json } = result;
  if (response.status === expected && isRecord(json) && json.ok === true) {
    return { ok: true, status: response.status, data: null };
  }
  return failure(response, json);
}

/* A display name as the server validated it: 1 to 32 characters. Anything else reads as no name (the greeting is
   then neutral); the interface renders it as text, never markup. */
export const DISPLAY_NAME_MAX = 32;

export function displayName(value: unknown): string | null {
  if (typeof value !== 'string') return null;
  const length = [...value].length;
  return length >= 1 && length <= DISPLAY_NAME_MAX ? value : null;
}

function parseUser(json: unknown): AccountUser | null {
  if (!isRecord(json) || !isRecord(json.user)) return null;
  const { id, email, created_at: createdAt, email_verified: verified, display_name: name } = json.user;
  if (typeof email !== 'string' || typeof createdAt !== 'string') return null;
  const user: AccountUser = { id: typeof id === 'string' && ACCOUNT_ID.test(id) ? id : null, email,
                              created_at: createdAt, display_name: displayName(name) };
  if (typeof verified === 'boolean') user.email_verified = verified;
  return user;
}

/* --- account ------------------------------------------------------------------- */

export type SessionResult =
  /* preferences: null when the server reports none (a server before Phase 4C.3) or reports them malformed. */
  | { state: 'signed-in'; user: AccountUser; preferences: AccountPreferences | null }
  | { state: 'signed-out' }
  /* The account routes are not mounted: accounts are off on this server. */
  | { state: 'unavailable' }
  /* Anything else: network failure, server error or an unexpected body. */
  | { state: 'error' };

/* Exactly:
   - 404, JSON or not: the account routes are not mounted (unavailable);
   - 200 that is not JSON (a static route fallback): unavailable;
   - 200 with a valid user: signed in; 401 with the documented code: signed out;
   - anything else, including a non-JSON 5xx proxy page, malformed JSON, an
     unexpected JSON shape and a network failure: a retryable error. */
export async function getSession(signal?: AbortSignal): Promise<SessionResult> {
  const result = await request('GET', '/api/account/me', undefined, signal);
  if ('ok' in result) return { state: 'error' };
  const { response, body } = result;
  if (response.status === 404) return { state: 'unavailable' };
  if (response.status === 200) {
    if (body.kind === 'not-json') return { state: 'unavailable' };
    const value = body.kind === 'json' ? body.value : null;
    const user = value !== null ? parseUser(value) : null;
    const preferences = user && isRecord(value) ? parsePreferences(value.preferences) : null;
    return user ? { state: 'signed-in', user, preferences } : { state: 'error' };
  }
  if (response.status === 401 && body.kind === 'json' && errorCode(body.value) === 'not_authenticated') {
    return { state: 'signed-out' };
  }
  return { state: 'error' };
}

export async function register(email: string, password: string): Promise<ApiResult<null>> {
  const result = await request('POST', '/api/account/register', { email, password });
  if ('ok' in result) return result;
  const { response, json } = result;
  if (response.status === 201 && parseUser(json)) return { ok: true, status: 201, data: null };
  return failure(response, json);
}

/* Sign-in, sign-out, signing out everywhere and a deletion request change who this browser is signed in as. Once the
   server has confirmed one (its cookie change has already arrived with the answer), the other windows are told
   (auth-signal.ts: one generic word, nothing about the account), and each asks the server again. */
function announcing<T>(result: ApiResult<T>): ApiResult<T> {
  if (result.ok) announceAuthChange();
  return result;
}

export async function login(email: string, password: string): Promise<ApiResult<null>> {
  const result = await request('POST', '/api/account/login', { email, password });
  if ('ok' in result) return result;
  const { response, json } = result;
  if (response.status === 200 && parseUser(json)) return announcing({ ok: true, status: 200, data: null });
  return failure(response, json);
}

export async function logout(account?: string): Promise<ApiResult<null>> {
  return announcing(await acknowledge('POST', '/api/account/logout', undefined, 200, account));
}

export async function getEntitlements(signal?: AbortSignal, account?: string): Promise<ApiResult<Entitlements>> {
  const result = await request('GET', '/api/account/entitlements', undefined, signal, account);
  if ('ok' in result) return result;
  const { response, json } = result;
  if (response.status === 200 && isRecord(json) && isRecord(json.entitlements)) {
    const tier = json.entitlements.tier;
    if (tier === 'free' || tier === 'paid') return { ok: true, status: 200, data: { tier } };
  }
  return failure(response, json);
}

/* --- profile (Phase 4C.2): the account's display name ----------------------------- */

/* Saves the signed-in account's display name; the server validates it and answers with the name it stored
   (trimmed and normalized). Only the name is sent: the account is the session's own. */
export async function updateProfile(name: string, account?: string): Promise<ApiResult<string>> {
  const result = await request('PUT', '/api/account/profile', { display_name: name }, undefined, account);
  if ('ok' in result) return result;
  const { response, json } = result;
  const saved = response.status === 200 && isRecord(json) && isRecord(json.profile) ? displayName(json.profile.display_name) : null;
  return saved ? { ok: true, status: 200, data: saved } : failure(response, json);
}

/* Saves the signed-in account's preferences (Phase 4C.3): either or both fields; the server checks each value, and a
   reasoning mode against what the account may use now. Answers with both values as stored. */
export async function updatePreferences(changes: { reasoningMode?: ReasoningMode | null; responseLength?: ResponseLength },
                                        account?: string): Promise<ApiResult<AccountPreferences>> {
  const body: Record<string, unknown> = {};
  if (changes.reasoningMode !== undefined) body.reasoning_mode = changes.reasoningMode;
  if (changes.responseLength !== undefined) body.response_length = changes.responseLength;
  const result = await request('PUT', '/api/account/preferences', body, undefined, account);
  if ('ok' in result) return result;
  const { response, json } = result;
  const saved = response.status === 200 && isRecord(json) ? parsePreferences(json.preferences) : null;
  return saved ? { ok: true, status: 200, data: saved } : failure(response, json);
}

/* The reasoning modes this account's chat may use now (GET /api/chat/reasoning-modes, the chat's own rule), the mode
   used when none is chosen, and the modes a Premium plan would add here. null data: reasoning modes are off here. */
export type ReasoningOffer = { allowed: ReasoningMode[]; defaultMode: ReasoningMode; premium: ReasoningMode[] };

export async function getReasoningModes(account?: string): Promise<ApiResult<ReasoningOffer | null>> {
  const result = await request('GET', '/api/chat/reasoning-modes', undefined, undefined, account);
  if ('ok' in result) return result;
  const { response, json } = result;
  if (response.status === 404) return { ok: true, status: 404, data: null };
  if (response.status === 200 && isRecord(json) && Array.isArray(json.modes) && Array.isArray(json.premium)
      && REASONING_MODES.includes(json.default as ReasoningMode)) {
    const known = (items: unknown[]) => REASONING_MODES.filter((mode) => items.includes(mode));
    const allowed = known(json.modes);
    if (allowed.length) return { ok: true, status: 200, data: { allowed, defaultMode: json.default as ReasoningMode, premium: known(json.premium) } };
  }
  return failure(response, json);
}

/* Another generated name to consider. Nothing is saved until updateProfile. */
export async function getNameSuggestion(account?: string): Promise<ApiResult<string>> {
  const result = await request('GET', '/api/account/profile/suggestion', undefined, undefined, account);
  if ('ok' in result) return result;
  const { response, json } = result;
  const suggestion = response.status === 200 && isRecord(json) ? displayName(json.suggestion) : null;
  return suggestion ? { ok: true, status: 200, data: suggestion } : failure(response, json);
}

/* --- account security (sessions, password, deletion request) --------------------- */

export type AccountSecurity = {
  sessions: boolean;
  password_change: boolean;
  deletion_request: boolean;
};

/* What this server lets a signed-in account manage. The route exists only
   where the server's account-security mode provides these operations; a 404
   means none of them is offered here, and the page shows none. */
export async function getAccountSecurity(account?: string): Promise<ApiResult<AccountSecurity>> {
  const result = await request('GET', '/api/account/security', undefined, undefined, account);
  if ('ok' in result) return result;
  const { response, json } = result;
  if (response.status === 200 && isRecord(json) && isRecord(json.security)) {
    const s = json.security;
    if (typeof s.sessions === 'boolean' && typeof s.password_change === 'boolean' &&
        typeof s.deletion_request === 'boolean') {
      return { ok: true, status: 200, data: {
        sessions: s.sessions, password_change: s.password_change, deletion_request: s.deletion_request,
      } };
    }
  }
  return failure(response, json);
}

/* Ends every other session of this account; this browser stays signed in. */
export function revokeOtherSessions(account?: string): Promise<ApiResult<null>> {
  return acknowledge('POST', '/api/account/sessions/revoke-others', {}, 200, account);
}

/* Ends every session of this account, this browser's included. */
export async function revokeAllSessions(account?: string): Promise<ApiResult<null>> {
  return announcing(await acknowledge('POST', '/api/account/sessions/revoke-all', {}, 200, account));
}

export function changePassword(currentPassword: string, newPassword: string, account?: string): Promise<ApiResult<null>> {
  return acknowledge('POST', '/api/account/password',
    { current_password: currentPassword, new_password: newPassword }, 200, account);
}

/* Requests deletion of the account: every session ends and sign-in closes. */
export async function requestAccountDeletion(currentPassword: string, account?: string): Promise<ApiResult<null>> {
  return announcing(await acknowledge('POST', '/api/account/deletion-request', { current_password: currentPassword },
    200, account));
}

/* --- recovery and verification ------------------------------------------------- */

export function requestRecovery(email: string): Promise<ApiResult<null>> {
  return acknowledge('POST', '/api/account/recovery/request', { email }, 202);
}

export function confirmRecovery(token: string, password: string): Promise<ApiResult<null>> {
  return acknowledge('POST', '/api/account/recovery/confirm', { token, password });
}

export function requestVerification(account?: string): Promise<ApiResult<null>> {
  return acknowledge('POST', '/api/account/email-verification/request', {}, 202, account);
}

export function confirmVerification(token: string): Promise<ApiResult<null>> {
  return acknowledge('POST', '/api/account/email-verification/confirm', { token });
}

/* --- billing ----------------------------------------------------------------------- */

export async function getBilling(account?: string): Promise<ApiResult<BillingStatus>> {
  const result = await request('GET', '/api/account/billing', undefined, undefined, account);
  if ('ok' in result) return result;
  const { response, json } = result;
  if (response.status === 200 && isRecord(json) && isRecord(json.billing)) {
    const b = json.billing;
    const status = typeof b.subscription_status === 'string' ? b.subscription_status : null;
    const end = typeof b.current_period_end === 'string' ? b.current_period_end : null;
    if (typeof b.cancel_at_period_end === 'boolean' && typeof b.portal_available === 'boolean') {
      return { ok: true, status: 200, data: {
        subscription_status: status, cancel_at_period_end: b.cancel_at_period_end,
        current_period_end: end, portal_available: b.portal_available,
      } };
    }
  }
  return failure(response, json);
}

/* Only exact HTTPS URLs on Stripe's own hosted pages are followed. */
export function trustedStripeUrl(value: unknown, host: 'checkout.stripe.com' | 'billing.stripe.com'): string | null {
  if (typeof value !== 'string' || value.length > 2048) return null;
  let url: URL;
  try {
    url = new URL(value);
  } catch {
    return null;
  }
  if (url.protocol !== 'https:' || url.hostname !== host || url.port !== '' ||
      url.username !== '' || url.password !== '') return null;
  return url.href;
}

async function billingRedirect(path: string, field: 'checkout_url' | 'portal_url',
                               host: 'checkout.stripe.com' | 'billing.stripe.com', account?: string): Promise<ApiResult<string>> {
  // The server chooses the Price, customer and every URL; no body is sent.
  const result = await request('POST', path, undefined, undefined, account);
  if ('ok' in result) return result;
  const { response, json } = result;
  if (response.status === 200 && isRecord(json)) {
    const url = trustedStripeUrl(json[field], host);
    if (url) return { ok: true, status: 200, data: url };
    return { ok: false, status: 200, code: 'untrusted_redirect', retryAfter: null };
  }
  return failure(response, json);
}

export function startCheckout(account?: string): Promise<ApiResult<string>> {
  return billingRedirect('/api/account/billing/checkout', 'checkout_url', 'checkout.stripe.com', account);
}

export function openBillingPortal(account?: string): Promise<ApiResult<string>> {
  return billingRedirect('/api/account/billing/portal', 'portal_url', 'billing.stripe.com', account);
}

/* --- the account's stored files (/api/files, a files deployment only) ---------------------------------------- */

export type StoredFile = {
  id: string;
  filename: string;
  size: number;
  /* When it stops being available (ISO 8601); after that it can only be deleted. */
  expires_at: string;
  available: boolean;
  /* When it was stored (ISO 8601), or null when the server did not say. Used to sort; shown as a date. */
  created_at: string | null;
  /* Who made it: attached by the customer, or created by Kalillac; null when the server did not say. */
  origin: 'uploaded' | 'generated' | null;
};

const FILE_ID = /^[A-Za-z0-9_-]{22}$/;

function parseFiles(json: unknown): StoredFile[] | null {
  if (!isRecord(json) || !Array.isArray(json.files)) return null;
  const files: StoredFile[] = [];
  for (const item of json.files) {
    if (!isRecord(item) || typeof item.id !== 'string' || !FILE_ID.test(item.id)
        || typeof item.filename !== 'string' || item.filename.length === 0 || item.filename.length > 255
        || typeof item.size !== 'number' || !Number.isSafeInteger(item.size) || item.size < 0
        || typeof item.expires_at !== 'string' || Number.isNaN(Date.parse(item.expires_at))
        || typeof item.available !== 'boolean') return null;
    // Optional facts: kept only when well formed, otherwise treated as not given (never guessed).
    const created = typeof item.created_at === 'string' && !Number.isNaN(Date.parse(item.created_at)) ? item.created_at : null;
    const origin = item.origin === 'uploaded' || item.origin === 'generated' ? item.origin : null;
    files.push({ id: item.id, filename: item.filename, size: item.size, expires_at: item.expires_at,
                 available: item.available, created_at: created, origin });
  }
  return files;
}

/* --- today's responses and stored-file space (Phase 4C.3) ----------------------------------------------------------
   Both are the server's own accounting, read for the signed-in account only, and shown exactly as given: the page
   never derives one of these figures from another, and never substitutes a figure of its own (such as the sum of
   the listed file sizes) when the server gives none. */

const COUNT_MAX = 1_000_000_000;
const BYTES_MAX = Number.MAX_SAFE_INTEGER;

function whole(value: unknown, max: number): number | null {
  return typeof value === 'number' && Number.isSafeInteger(value) && value >= 0 && value <= max ? value : null;
}

/* The account's daily response allowance (GET /api/account/usage, its `allowance` object). `used` counts what the
   allowance has charged today; `reserved` is what requests still in progress are holding; `remaining` is what the
   server says is left. `resets_at` is when a new allowance begins (ISO 8601). */
export type DailyAllowance = { limit: number; used: number; reserved: number; remaining: number; resetsAt: string };

/* 'not-enforced': the server says this deployment applies no daily allowance (allowance_status "not_enforced").
   `null`: the server answered but reports no allowance and says nothing more (a server without the report). A malformed
   allowance is a failure, never a partial figure. */
export async function getUsage(account?: string): Promise<ApiResult<DailyAllowance | 'not-enforced' | null>> {
  const result = await request('GET', '/api/account/usage', undefined, undefined, account);
  if ('ok' in result) return result;
  const { response, json } = result;
  if (response.status === 200 && isRecord(json)) {
    const a = json.allowance;
    if (a === undefined || a === null) {
      return { ok: true, status: 200, data: json.allowance_status === 'not_enforced' ? 'not-enforced' : null };
    }
    if (isRecord(a)) {
      const limit = whole(a.limit, COUNT_MAX);
      const used = whole(a.used, COUNT_MAX);
      const reserved = whole(a.reserved, COUNT_MAX);
      const remaining = whole(a.remaining, COUNT_MAX);
      const resetsAt = typeof a.resets_at === 'string' && !Number.isNaN(Date.parse(a.resets_at)) ? a.resets_at : null;
      if (limit !== null && limit > 0 && used !== null && reserved !== null && remaining !== null && resetsAt !== null) {
        return { ok: true, status: 200, data: { limit, used, reserved, remaining, resetsAt } };
      }
    }
    return { ok: false, status: 200, code: null, retryAfter: null };
  }
  return failure(response, json);
}

/* The account's stored-file space as the file store counts it (GET /api/account/storage): bytes and files used,
   held by uploads in progress, remaining, and the limits; and, where the server says, how much of what is used is in
   expired files that still count until they are cleared away (null when not said). */
export type StorageSummary = {
  usedBytes: number; limitBytes: number; reservedBytes: number; remainingBytes: number;
  filesUsed: number; filesLimit: number; filesReserved: number; filesRemaining: number;
  expiredBytes: number | null; expiredFiles: number | null;
  /* Whether this account may add files now (the server's can_add), or null when it did not say. */
  canAdd: boolean | null;
};

export async function getStorage(account?: string): Promise<ApiResult<StorageSummary>> {
  const result = await request('GET', '/api/account/storage', undefined, undefined, account);
  if ('ok' in result) return result;
  const { response, json } = result;
  if (response.status === 200 && isRecord(json)) {
    const s = isRecord(json.storage) ? json.storage : json;
    // A deployment without file storage says so; that is no storage to show, as when the route is not mounted.
    if (s.status === 'not_offered') return { ok: false, status: 404, code: 'not_offered', retryAfter: null };
    const values = {
      usedBytes: whole(s.used_bytes, BYTES_MAX), limitBytes: whole(s.limit_bytes, BYTES_MAX),
      reservedBytes: whole(s.reserved_bytes, BYTES_MAX), remainingBytes: whole(s.remaining_bytes, BYTES_MAX),
      filesUsed: whole(s.files_used, COUNT_MAX), filesLimit: whole(s.files_limit, COUNT_MAX),
      filesReserved: whole(s.files_reserved, COUNT_MAX), filesRemaining: whole(s.files_remaining, COUNT_MAX),
    };
    if (Object.values(values).every((value) => value !== null)) {
      const expiredBytes = whole(s.expired_bytes, BYTES_MAX);
      const expiredFiles = whole(s.expired_files, COUNT_MAX);
      return { ok: true, status: 200, data: { ...(values as Omit<StorageSummary, 'expiredBytes' | 'expiredFiles' | 'canAdd'>),
        expiredBytes, expiredFiles, canAdd: typeof s.can_add === 'boolean' ? s.can_add : null } };
    }
    return { ok: false, status: 200, code: null, retryAfter: null };
  }
  return failure(response, json);
}

/* What Kalillac Premium would add for this signed-in Free account, as this deployment says: the reasoning
   modes only a verified Premium plan may use (the chat's own rule), and whether adding files needs Premium
   (the account may not add any now). Anything not clearly answered counts as not offered, so nothing is
   advertised that this deployment does not provide. */
export type PremiumCapabilities = { deepReasoning: boolean; files: boolean };

export async function getPremiumCapabilities(filesOffered: boolean, account?: string): Promise<PremiumCapabilities> {
  const [modes, files] = await Promise.all([
    request('GET', '/api/chat/reasoning-modes'),
    filesOffered ? request('GET', '/api/files', undefined, undefined, account) : Promise.resolve(null),
  ]);
  const deepReasoning = modes !== null && !('ok' in modes) && modes.response.status === 200
    && isRecord(modes.json) && Array.isArray(modes.json.premium) && modes.json.premium.includes('deep');
  const filesNeedPremium = files !== null && !('ok' in files) && files.response.status === 200
    && isRecord(files.json) && files.json.can_add === false;
  return { deepReasoning, files: filesNeedPremium };
}

/* The signed-in account's files, expired ones included (they can only be deleted). */
export async function listFiles(account?: string): Promise<ApiResult<StoredFile[]>> {
  const result = await request('GET', '/api/files', undefined, undefined, account);
  if ('ok' in result) return result;
  const { response, json } = result;
  const files = response.status === 200 ? parseFiles(json) : null;
  return files ? { ok: true, status: 200, data: files } : failure(response, json);
}

/* Deletes one of the account's files from storage. */
export async function deleteFile(id: string, account?: string): Promise<ApiResult<null>> {
  if (!FILE_ID.test(id)) return { ok: false, status: 0, code: null, retryAfter: null };
  const result = await request('DELETE', `/api/files/${id}`, undefined, undefined, account);
  if ('ok' in result) return result;
  const { response, json } = result;
  if (response.status === 200 && isRecord(json) && json.deleted === true) {
    return { ok: true, status: 200, data: null };
  }
  return failure(response, json);
}

/* The address a stored, still-available file downloads from (an attachment, never rendered). */
export function fileDownloadPath(id: string): string | null {
  return FILE_ID.test(id) ? `/api/files/${id}` : null;
}

/* What this deployment's plans include, as the server enforces them (GET /api/plan): daily response
   allowances, the reasoning modes only Premium may use, and the file capabilities. Public and read-only.
   Every value is checked; anything missing or malformed is null, so the page never states an allowance the
   server did not give. There is no price: none is configured in the application. */
export type PlanFacts = {
  daily: { anonymous: number | null; free: number | null; premium: number | null };
  reasoning: { modes: string[]; premiumOnly: string[] } | null;
  files: {
    tier: 'paid' | 'any'; inSpaces: boolean; createFormats: string[]; uploadTypes: string[];
    uploadMaxMb: number; storageMb: number; maxStoredFiles: number; keptDays: number;
  } | null;
};

const MODE_NAMES = ['quick', 'balanced', 'deep'];
const FORMAT_NAME = /^[a-z]{2,5}$/;

function count(value: unknown, max = 1_000_000): number | null {
  return typeof value === 'number' && Number.isSafeInteger(value) && value > 0 && value <= max ? value : null;
}

function names(value: unknown, allowed?: string[]): string[] | null {
  if (!Array.isArray(value) || value.length > 20) return null;
  const found = value.filter((item): item is string => typeof item === 'string'
    && (allowed ? allowed.includes(item) : FORMAT_NAME.test(item)));
  return found.length === value.length ? found : null;
}

export async function getPlanFacts(): Promise<PlanFacts | null> {
  const result = await request('GET', '/api/plan');
  if ('ok' in result || result.response.status !== 200 || !isRecord(result.json)) return null;
  const json = result.json;
  const daily = isRecord(json.daily_responses) ? json.daily_responses : {};
  const facts: PlanFacts = {
    daily: { anonymous: count(daily.anonymous), free: count(daily.free), premium: count(daily.premium) },
    reasoning: null,
    files: null,
  };
  if (isRecord(json.reasoning)) {
    const modes = names(json.reasoning.modes, MODE_NAMES);
    const premiumOnly = names(json.reasoning.premium_only, MODE_NAMES);
    if (modes && premiumOnly) facts.reasoning = { modes, premiumOnly };
  }
  if (isRecord(json.files)) {
    const f = json.files;
    const createFormats = names(f.create_formats);
    const uploadTypes = names(f.upload_types);
    const uploadMaxMb = count(f.upload_max_mb, 1024);
    const storageMb = count(f.storage_mb, 1_000_000);
    const maxStoredFiles = count(f.max_stored_files);
    const keptDays = count(f.kept_days, 3650);
    if ((f.tier === 'paid' || f.tier === 'any') && typeof f.in_spaces === 'boolean' && createFormats && uploadTypes
        && uploadMaxMb && storageMb && maxStoredFiles && keptDays) {
      facts.files = { tier: f.tier, inSpaces: f.in_spaces, createFormats, uploadTypes, uploadMaxMb, storageMb,
                      maxStoredFiles, keptDays };
    }
  }
  return facts;
}
