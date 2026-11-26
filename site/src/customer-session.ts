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
   server decides every request). Each tag is used for one Send only: taking it starts a new one with a new salt, so two
   handoffs never carry the same tag. Kept in this page's memory until then. */
let handoffTag: { generation: number; value: string } | null = null;
let handoffTagRequests = 0;

function toHex(bytes: Uint8Array): string {
  return Array.from(bytes, (byte) => byte.toString(16).padStart(2, '0')).join('');
}

function prepareHandoffTag() {
  handoffTag = null;
  const mine = ++handoffTagRequests;
  const asked = generation;
  const who = account;
  if (presence !== 'signed-in' || who === null) return;
  const crypto = typeof window !== 'undefined' ? window.crypto : undefined;
  if (!crypto?.subtle || typeof crypto.getRandomValues !== 'function' || typeof TextEncoder !== 'function') return;
  const salt = toHex(crypto.getRandomValues(new Uint8Array(16)));
  crypto.subtle.digest('SHA-256', new TextEncoder().encode(`${salt}:${who}`)).then((digest) => {
    if (mine === handoffTagRequests && asked === generation && who === account) {
      handoffTag = { generation: asked, value: `${salt}.${toHex(new Uint8Array(digest))}` };
    }
  }, () => { /* no tag: the chat then neither shows nor sends the message */ });
}

/* For one Send: "anonymous" when the server said no one is signed in; the tag when it named an account and the tag is
   ready (it is then used up, and a new one with a new salt is prepared for any later Send); "unknown" otherwise (not
   yet answered, could not answer, or no tag). Read synchronously when Send is pressed. */
export function handoffAccount(): string {
  if (presence === 'signed-out') return 'anonymous';
  if (presence === 'signed-in' && handoffTag !== null && handoffTag.generation === generation) {
    const value = handoffTag.value;
    prepareHandoffTag();
    return value;
  }
  return 'unknown';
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
