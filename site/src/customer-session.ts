/* What the site knows about the visitor's account, in this page's memory only.

   Nothing here makes a request or stores anything in the browser. Whoever asks the server reports the answer
   here: the account pages (their own session check), and on the public pages customer-check.ts, through the same
   account client and endpoints. The header and the homepage then offer a signed-in customer the way around (Chat,
   My Spaces, Account, Sign out) instead of Sign in and Create account, and do not offer Premium to a customer who
   has it. A full page load starts from 'unknown', which shows neither (nothing account-related is claimed before
   the server has answered). 'unresolved' means the server was asked and could not say: the page then offers
   sign-in, which is always safe. None of this is authorization: the server decides on every request what an
   account may do.

   Session generation (Phase 4B final corrections). Answers arrive asynchronously, so each one is tied to the
   session it was asked about. `generation` changes whenever the session may have changed hands: a sign-in, a
   sign-out, a different account in an answer, an answer that the session ended, and a page restored from the
   back/forward cache. A caller notes the generation when it asks and reports its answer with it; an answer whose
   generation has passed is dropped, so a late answer can never bring back a session that was signed out, or show
   one account's plan for another.

   The chat workspace can send a customer here with the Space and conversation they were in
   (/account?space=<id>&conversation=<id>): that pair is kept here, checked, so the account pages and the
   header can offer the way straight back to it. */
import { useSyncExternalStore } from 'react';
import { onAuthChange } from '@/auth-signal';

export type Presence = 'unknown' | 'signed-in' | 'signed-out' | 'unresolved';
/* A signed-in account's plan, from GET /api/account/entitlements: 'unknown' until asked or answered. */
export type Plan = 'unknown' | 'free' | 'paid' | 'unresolved';
export type ReturnTarget = { space: string; conversation: string | null };

const ID = /^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/;
const CHAT = '/app/';

let presence: Presence = 'unknown';
let plan: Plan = 'unknown';
let generation = 0;
// Which account the signed-in session belongs to, as the server named it (compared, never shown or stored).
let account: string | null = null;
let returnTarget: ReturnTarget | null = null;
let signOutHandler: (() => Promise<boolean>) | null = null;
const listeners = new Set<() => void>();
type Snapshot = { presence: Presence; plan: Plan; generation: number; returnTarget: ReturnTarget | null };
let snapshot: Snapshot = { presence, plan, generation, returnTarget };

function changed() {
  snapshot = { presence, plan, generation, returnTarget };
  listeners.forEach((listener) => listener());
}

export function currentSession(): Snapshot {
  return snapshot;
}

function subscribe(listener: () => void) {
  listeners.add(listener);
  return () => { listeners.delete(listener); };
}

/* Which account the homepage shows, for its handoff to the chat (App.tsx writes it beside the envelope; frontend/app.js
   compares it with the chat's own account answer before it shows or sends a handed message). A one-way tag: a random
   128-bit salt and the SHA-256 of "<salt>:<the address the server named>". It holds no address or account id, but it
   is account-associated (pseudonymous) information, not anonymous: anyone who can read it can test a guessed address
   against it. It is a consistency check between this page and the chat, never authentication or authorization (the
   server decides every request). Kept in this page's memory.

   Lifecycle (Phase 4C.2 submission lifecycle). A tag is prepared for the current session generation; its state is
   pending, ready or failed (a failure includes a synchronous exception and a rejected digest). A Send asks for the
   origin with prepareHandoffOrigin and waits for it (the composer keeps the text meanwhile); the tag is spent only when
   a handoff writes it to storage (spendHandoffOrigin), whether or not that handoff then succeeds, and a new one with a
   new salt is prepared at once. So two handoffs never carry the same tag, and a Send never hands over "unknown". */
type TagState = { generation: number; status: 'pending' | 'ready' | 'failed'; value: string | null };
let handoffTag: TagState | null = null;
const originWaiters = new Set<() => void>();

function notifyOriginWaiters() {
  originWaiters.forEach((waiter) => waiter());
}

function toHex(bytes: Uint8Array): string {
  return Array.from(bytes, (byte) => byte.toString(16).padStart(2, '0')).join('');
}

function prepareHandoffTag() {
  const asked = generation;
  const who = account;
  handoffTag = null;
  if (presence !== 'signed-in' || who === null) return;
  const state: TagState = { generation: asked, status: 'pending', value: null };
  handoffTag = state;
  const settle = (value: string | null) => {
    if (handoffTag !== state || asked !== generation || who !== account) return;   // Superseded: changes nothing.
    state.status = value === null ? 'failed' : 'ready';
    state.value = value;
    notifyOriginWaiters();
  };
  try {
    const crypto = typeof window !== 'undefined' ? window.crypto : undefined;
    if (!crypto?.subtle || typeof crypto.getRandomValues !== 'function' || typeof TextEncoder !== 'function') {
      settle(null);
      return;
    }
    const salt = toHex(crypto.getRandomValues(new Uint8Array(16)));
    Promise.resolve(crypto.subtle.digest('SHA-256', new TextEncoder().encode(salt + ':' + who))).then(
      (digest) => settle(salt + '.' + toHex(new Uint8Array(digest))), () => settle(null));
  } catch {
    settle(null);                                   // A synchronous failure is a failed preparation, never a tag.
  }
}

/* What a Send may hand over: no account ("anonymous"), or one account's tag, both for the session generation they were
   prepared in. */
export type HandoffOrigin = { kind: 'anonymous'; generation: number; value: 'anonymous' }
  | { kind: 'tag'; generation: number; value: string };
/* Why none could be prepared: the server could not say who is signed in ('unconfirmed'), the tag could not be made
   ('preparation'), the account changed while waiting ('changed'), or it took too long ('timeout'). */
export type HandoffOriginFailure = { kind: 'unavailable'; reason: 'unconfirmed' | 'preparation' | 'changed' | 'timeout' };

/* Waits (at most limitMs) until the origin of a Send pressed now is known. A Send pressed while the page had not yet
   heard from the server takes the first answer that arrives; once an account (or no account) was known, any change of
   session generation while waiting fails with 'changed', so a message is never moved to an account the page was not
   showing when Send was pressed. A failed tag is prepared afresh once per call. Never rejects. */
export function prepareHandoffOrigin(limitMs: number): Promise<HandoffOrigin | HandoffOriginFailure> {
  return new Promise((resolve) => {
    let bound: number | null = presence === 'signed-in' || presence === 'signed-out' ? generation : null;
    let retried = false;
    let done = false;
    let timer = 0;
    const finish = (result: HandoffOrigin | HandoffOriginFailure) => {
      if (done) return;
      done = true;
      window.clearTimeout(timer);
      originWaiters.delete(check);
      listeners.delete(check);
      resolve(result);
    };
    const check = () => {
      if (done) return;
      if (presence === 'unknown') {
        if (bound !== null) finish({ kind: 'unavailable', reason: 'changed' });   // Forgotten: someone signed in or out.
        return;                                                                    // Still asking: keep waiting.
      }
      if (bound === null) bound = generation;                                      // The first answer since Send.
      if (generation !== bound) return finish({ kind: 'unavailable', reason: 'changed' });
      if (presence === 'unresolved') return finish({ kind: 'unavailable', reason: 'unconfirmed' });
      if (presence === 'signed-out') return finish({ kind: 'anonymous', generation, value: 'anonymous' });
      if (account === null) return;                                               // Signed in, address still to come.
      if (handoffTag === null || handoffTag.generation !== generation) prepareHandoffTag();
      const state = handoffTag;
      if (state === null) return;
      if (state.status === 'ready' && state.value !== null) return finish({ kind: 'tag', generation, value: state.value });
      if (state.status === 'failed') {
        if (retried) return finish({ kind: 'unavailable', reason: 'preparation' });
        retried = true;
        prepareHandoffTag();
        check();
      }
    };
    timer = window.setTimeout(() => finish({ kind: 'unavailable', reason: 'timeout' }), limitMs);
    originWaiters.add(check);
    listeners.add(check);
    check();
  });
}

/* Whether a prepared origin may still be written now: the same session generation, and (for an account) the same
   unspent tag. Checked synchronously right before the handoff is written. */
export function handoffOriginCurrent(origin: HandoffOrigin): boolean {
  if (origin.generation !== generation) return false;
  if (origin.kind === 'anonymous') return presence === 'signed-out';
  return presence === 'signed-in' && handoffTag !== null && handoffTag.generation === generation
    && handoffTag.status === 'ready' && handoffTag.value === origin.value;
}

/* A tag written to storage is spent, whether or not that handoff then succeeds: a new one, with a new salt, is prepared
   for any later Send. */
export function spendHandoffOrigin(origin: HandoffOrigin) {
  if (origin.kind === 'tag' && handoffTag !== null && handoffTag.value === origin.value) prepareHandoffTag();
}

/* A new session generation: every answer asked about the previous one is now stale. */
function nextGeneration(next: Presence, who: string | null) {
  generation += 1;
  presence = next;
  account = who;
  plan = 'unknown';
  if (next === 'signed-out') returnTarget = null;
  prepareHandoffTag();
  changed();
}

/* A session answer from GET /api/account/me, asked during generation `asked`. Returns whether it was applied.
   An answer asked before the session last changed is dropped. The same signed-in account answering again keeps the
   generation (and its plan); a different account, or any other answer than the current one, starts a new one. */
export function reportSession(asked: number, answer: Presence, who: string | null = null): boolean {
  if (asked !== generation) return false;
  if (answer === 'signed-in' && presence === 'signed-in' && who !== null && who === account) return true;
  if (answer !== 'signed-in' && answer === presence) return true;
  nextGeneration(answer, answer === 'signed-in' ? who : null);
  return true;
}

/* A sign-in that just succeeded (the account pages): a new session, whoever it is. */
export function markSignedIn() {
  nextGeneration('signed-in', null);
}

/* A sign-out that just succeeded, or a session the server ended: a new generation in every case. */
export function markSignedOut() {
  nextGeneration('signed-out', null);
}

/* A plan answer from GET /api/account/entitlements, asked during generation `asked`. Dropped unless that session is
   still the signed-in one. */
export function setPlan(asked: number, next: Plan): boolean {
  if (asked !== generation || presence !== 'signed-in') return false;
  if (next !== plan) {
    plan = next;
    changed();
  }
  return true;
}

/* A page restored from the back/forward cache may show an answer that is no longer true (the customer signed
   out in the chat, or in another tab): it is forgotten, every answer still on its way is dropped, and it is asked
   again. */
export function forgetSession() {
  nextGeneration('unknown', null);
}

/* Another window of this browser signed in or out (auth-signal.ts): the same as a restore. What this page knew is
   forgotten at once and every answer still on its way is dropped; the page that shows the session asks again
   (customer-check.ts on the public pages, the account pages' own check), and only that answer counts. */
onAuthChange(forgetSession, () => {});

export function useCustomerSession() {
  return useSyncExternalStore(subscribe, () => snapshot);
}

/* Reads, once, the address the chat opened the account pages with: exactly
   [?show=billing][&]space=<id>[&conversation=<id>], or ?show=billing alone. Any other address is ignored, so
   the way back only ever leads into the chat workspace. Returns whether Billing was asked for. */
const ID_SOURCE = '[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}';
const FROM_CHAT = new RegExp(`^\\?(show=billing&)?space=(${ID_SOURCE})(?:&conversation=(${ID_SOURCE}))?$`);

export function takeArrival(search: string): { billing: boolean } {
  if (search === '?show=billing') return { billing: true };
  const found = FROM_CHAT.exec(search);
  if (!found || !ID.test(found[2]) || (found[3] !== undefined && !ID.test(found[3]))) return { billing: false };
  returnTarget = { space: found[2], conversation: found[3] ?? null };
  changed();
  return { billing: !!found[1] };
}

export function chatHref(target: ReturnTarget | null): string {
  if (!target) return CHAT;
  return `${CHAT}?space=${target.space}${target.conversation ? `&conversation=${target.conversation}` : ''}`;
}

export const SPACES_HREF = `${CHAT}?spaces=open`;

/* The account pages register how to sign out (their own API client); the header calls it. */
export function registerSignOut(handler: () => Promise<boolean>) {
  signOutHandler = handler;
}

export async function signOut(): Promise<boolean> {
  if (!signOutHandler) return false;
  const ok = await signOutHandler();
  if (ok) markSignedOut();
  return ok;
}
