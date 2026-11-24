/* What the site knows about the visitor's account, in this page's memory only.

   Nothing here makes a request or stores anything in the browser. Whoever asks the server reports the answer
   here: the account pages (their own session check), and on the public pages customer-check.ts (Phase 4B
   corrections), through the same account client and endpoints. The header and the homepage then offer a
   signed-in customer the way around (Chat, My Spaces, Account, Sign out) instead of Sign in and Create account,
   and do not offer Premium to a customer who has it. A full page load starts again from 'unknown', which shows
   neither (nothing account-related is claimed before the server has answered). 'unresolved' means the server was
   asked and could not say (a network or server failure): the page then offers sign-in, which is always safe.
   None of this is authorization: the server decides on every request what an account may do.

   The chat workspace can send a customer here with the Space and conversation they were in
   (/account?space=<id>&conversation=<id>): that pair is kept here, checked, so the account pages and the
   header can offer the way straight back to it. */
import { useSyncExternalStore } from 'react';

export type Presence = 'unknown' | 'signed-in' | 'signed-out' | 'unresolved';
/* A signed-in account's plan, from GET /api/account/entitlements: 'unknown' until asked or answered. */
export type Plan = 'unknown' | 'free' | 'paid' | 'unresolved';
export type ReturnTarget = { space: string; conversation: string | null };

const ID = /^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/;
const CHAT = '/app/';

let presence: Presence = 'unknown';
let plan: Plan = 'unknown';
let returnTarget: ReturnTarget | null = null;
let signOutHandler: (() => Promise<boolean>) | null = null;
const listeners = new Set<() => void>();
type Snapshot = { presence: Presence; plan: Plan; returnTarget: ReturnTarget | null };
let snapshot: Snapshot = { presence, plan, returnTarget };

function changed() {
  snapshot = { presence, plan, returnTarget };
  listeners.forEach((listener) => listener());
}

export function currentSession(): Snapshot {
  return snapshot;
}

function subscribe(listener: () => void) {
  listeners.add(listener);
  return () => { listeners.delete(listener); };
}

export function setPresence(next: Presence) {
  if (next === presence) return;
  presence = next;
  // A plan belongs to the account that was signed in: any other answer forgets it.
  if (next !== 'signed-in') plan = 'unknown';
  if (next === 'signed-out') returnTarget = null;
  changed();
}

export function setPlan(next: Plan) {
  if (next === plan || presence !== 'signed-in') return;
  plan = next;
  changed();
}

/* A page restored from the back/forward cache may show an answer that is no longer true (the customer signed
   out in the chat, or in another tab): it is forgotten, so it is asked again. */
export function forgetSession() {
  if (presence === 'unknown' && plan === 'unknown') return;
  presence = 'unknown';
  plan = 'unknown';
  changed();
}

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
  if (ok) setPresence('signed-out');
  return ok;
}
