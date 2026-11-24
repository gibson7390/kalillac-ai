/* The public pages' own question to the server (Phase 4B corrections): is this browser signed in, and on which
   plan? Asked only where the deployment offers accounts, through the account pages' own client and the same two
   endpoints the account pages and the chat use (GET /api/account/me, then GET /api/account/entitlements for a
   signed-in account). The answer goes to customer-session.ts, where the header and the homepage read it.

   It decides only what the page offers (Sign in or My Spaces, Upgrade or Manage subscription). The server alone
   decides what an account may do: nothing here grants or withholds anything. */
import { getEntitlements, getSession, logout } from '@/account/account-api';
import { currentSession, forgetSession, registerSignOut, setPlan, setPresence } from '@/customer-session';

let pending: Promise<void> | null = null;

async function ask(): Promise<void> {
  if (currentSession().presence === 'unknown') {
    const session = await getSession();
    setPresence(session.state === 'signed-in' ? 'signed-in'
      : session.state === 'signed-out' ? 'signed-out'
      // Accounts are not mounted on this server, or the answer could not be read: sign-in stays on offer.
      : 'unresolved');
  }
  const now = currentSession();
  if (now.presence === 'signed-in' && now.plan === 'unknown') {
    const plan = await getEntitlements();
    // Asked again only if the customer is still signed in by the time it answers.
    if (currentSession().presence === 'signed-in') setPlan(plan.ok ? plan.data.tier : 'unresolved');
  }
}

/* Asks what is not yet known, once at a time; a page that already knows (the account pages asked) asks nothing
   more, except for a signed-in account's plan. */
export function checkCustomer(): Promise<void> {
  if (!pending) pending = ask().finally(() => { pending = null; });
  return pending;
}

/* A page shown again from the back/forward cache asks again: the customer may have signed out meanwhile. */
export function recheckOnRestore(event: PageTransitionEvent) {
  if (!event.persisted) return;
  forgetSession();
  void checkCustomer();
}

/* The header's Sign out works on every page. The account pages register their own handler when they load (it also
   carries their "signed out" notice), which replaces this one. */
registerSignOut(async () => (await logout()).ok);
