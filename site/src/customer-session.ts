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
/* The generation a session answer was asked in, when that answer started the current generation (reportSession); null
   when something else did (a sign-in or sign-out here, a restore, another window's change). A Send pressed before the
   page had any answer is bound only to an answer to a question asked while it was pending (prepareHandoffOrigin). */
let answeredFrom: number | null = null;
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
   origin with prepareHandoffOrigin and waits for it (the composer keeps the text meanwhile); the tag is spent once a
   handoff has tried to write it to storage (spendHandoffOrigin), whether or not that handoff then succeeds, and a new
   one with a new salt is prepared at once. So two handoffs never carry the same tag, and a Send never hands over
   "unknown". */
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

/* What a Send may hand over: no account ("anonymous"), or one account's tag. Both belong to the session generation the
   Send was bound to, and to its deadline (expiresAt, on this page's clock). */
export type HandoffOrigin = { kind: 'anonymous'; generation: number; expiresAt: number; value: 'anonymous' }
  | { kind: 'tag'; generation: number; expiresAt: number; value: string };
/* Why none could be prepared: the server could not say who is signed in ('unconfirmed'), the tag could not be made
   ('preparation'), the account changed while waiting ('changed'), or it took too long ('timeout'). */
export type HandoffOriginFailure = { kind: 'unavailable'; reason: 'unconfirmed' | 'preparation' | 'changed' | 'timeout' };
/* The account answer of a check (customer-check.ts checkCustomer), given as soon as the server has said who is signed
   in, never after the plan: 'answered' with the session generation that answer left the page in, or 'superseded' when
   a newer check or a change of session overtook it before it could be applied. */
export type AccountAnswer = { kind: 'answered'; generation: number } | { kind: 'superseded' };

const clock = () => (typeof performance !== 'undefined' && typeof performance.now === 'function'
  ? performance.now() : Date.now());

/* A Send's submission intent (Phase 4C.2 account recheck correction). Called synchronously when Send is pressed. Its
   one deadline (limitMs) starts here and covers everything the Send waits for:
   - the account answer, including the recheck it asks for when the page could not say who is signed in;
   - the tag;
   - and, through expiresAt (checked by handoffOriginCurrent right before the handoff is written and again before the
     chat is opened), the handoff itself.

   The intent is bound once, to one authentication context, and never moved:
   - signed in, or no one signed in, when Send was pressed: that session;
   - could not say (unresolved): the account answer of the recheck this Send asked for (`recheck`). The answer counts,
     not the plan asked for after it. A recheck overtaken by another check, or by any change of session, cancels the
     Send;
   - no answer yet (unknown): the first answer to a question asked while the Send was waiting. Anything else that
     changes the session first cancels it.
   Once bound, any change of session generation fails as 'changed', whichever account answers next, the same one
   included. So an intent never takes a newer context, nor a tag prepared for another generation. Never rejects;
   settles once. */
export function prepareHandoffOrigin(limitMs: number, recheck: (() => Promise<AccountAnswer>) | null = null)
  : Promise<HandoffOrigin | HandoffOriginFailure> {
  return new Promise((resolve) => {
    const asked = generation;
    const expiresAt = clock() + limitMs;
    let bound: number | null = presence === 'signed-in' || presence === 'signed-out'
      || (presence === 'unresolved' && recheck === null) ? asked : null;
    let rechecking = bound === null && recheck !== null;
    let retried = false;
    let done = false;
    let timer = 0;
    const finish = (result: HandoffOrigin | HandoffOriginFailure) => {
      if (done) return;
      done = true;
      window.clearTimeout(timer);
      originWaiters.delete(check);
      listeners.delete(check);
      // Past the deadline, nothing is handed over, even an origin that became ready just now.
      resolve(result.kind !== 'unavailable' && clock() >= expiresAt ? { kind: 'unavailable', reason: 'timeout' } : result);
    };
    const cancelled = () => finish({ kind: 'unavailable', reason: 'changed' });
    const check = () => {
      if (done) return;
      if (bound === null) {
        if (rechecking) {
          // Only this Send's own recheck binds it. A session forgotten meanwhile (a restore, another window's change)
          // has changed hands: cancelled at once, without waiting for the overtaken recheck to settle.
          if (presence === 'unknown' && generation !== asked) cancelled();
          return;
        }
        if (generation === asked) return;                                   // No answer yet: keep waiting.
        if (generation !== asked + 1 || answeredFrom !== asked) return cancelled();
        bound = generation;                                                 // The first answer since Send.
      }
      if (generation !== bound) return cancelled();
      if (presence === 'unresolved' || presence === 'unknown') return finish({ kind: 'unavailable', reason: 'unconfirmed' });
      if (presence === 'signed-out') return finish({ kind: 'anonymous', generation: bound, expiresAt, value: 'anonymous' });
      if (account === null) return;                                         // Signed in, address still to come.
      if (handoffTag === null || handoffTag.generation !== bound) prepareHandoffTag();
      const state = handoffTag;
      if (state === null || state.generation !== bound) return;
      if (state.status === 'ready' && state.value !== null) {
        return finish({ kind: 'tag', generation: bound, expiresAt, value: state.value });
      }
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
    if (rechecking && recheck !== null) {
      let answer: Promise<AccountAnswer>;
      try {
        answer = recheck();                                // Asked now, in the generation of this Send.
      } catch (error) {
        answer = Promise.reject(error);
      }
      answer.then((found) => {
        if (done) return;
        // Its answer must be the one the session still holds; anything newer has overtaken this Send.
        if (found.kind !== 'answered' || found.generation !== generation) return cancelled();
        rechecking = false;
        bound = found.generation;
        check();
      }, () => finish({ kind: 'unavailable', reason: 'unconfirmed' }));
    }
    check();
  });
}

/* Whether a prepared origin may still be written now: before its deadline, the same session generation, and (for an
   account) the same unspent tag. Checked synchronously right before the handoff is written, and again before the chat
   is opened. */
export function handoffOriginCurrent(origin: HandoffOrigin): boolean {
  if (clock() >= origin.expiresAt || origin.generation !== generation) return false;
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
function nextGeneration(next: Presence, who: string | null, from: number | null = null) {
  generation += 1;
  answeredFrom = from;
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
  nextGeneration(answer, answer === 'signed-in' ? who : null, asked);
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
