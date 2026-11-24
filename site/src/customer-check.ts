/* The public pages' own question to the server: is this browser signed in, and on which plan? Asked only where the
   deployment offers accounts, through the account pages' own client and the same two endpoints the account pages and
   the chat use (GET /api/account/me, then GET /api/account/entitlements for a signed-in account). The answers go to
   customer-session.ts, where the header and the homepage read them.

   Ownership (Phase 4B final corrections). Each check is one operation: starting a check supersedes the one before
   (whose requests are aborted, and whose answers are ignored even if they arrive anyway), and each answer is
   reported with the session generation it was asked in, so customer-session.ts drops it if the session changed
   meanwhile (a sign-out, another account, a page restored from the back/forward cache). A public page checks every
   time it is shown -- a load, an in-app return from another page, a restore -- so it never keeps using an old answer;
   nothing polls.

   It decides only what the page offers (Sign in or My Spaces, Upgrade or Manage subscription). The server alone
   decides what an account may do: nothing here grants or withholds anything. */
import { getEntitlements, getSession, logout } from '@/account/account-api';
import { currentSession, forgetSession, registerSignOut, reportSession, setPlan } from '@/customer-session';

let latest = 0;
let controller: AbortController | null = null;

/* Asks who is signed in, and for a signed-in account its plan. The returned promise settles when this check is done
   or has been superseded; only the latest check may change anything. */
export async function checkCustomer(): Promise<void> {
  const mine = ++latest;
  controller?.abort();
  const own = new AbortController();
  controller = own;
  const current = () => mine === latest;

  const askedSession = currentSession().generation;
  const session = await getSession(own.signal);
  if (!current()) return;
  reportSession(askedSession, session.state === 'signed-in' ? 'signed-in'
    : session.state === 'signed-out' ? 'signed-out'
    // Accounts are not mounted on this server, or the answer could not be read: sign-in stays on offer.
    : 'unresolved', session.state === 'signed-in' ? session.user.email : null);

  const now = currentSession();
  if (now.presence !== 'signed-in') return;
  // The plan belongs to the session as it is now; setPlan drops it if that session has changed by the time it comes.
  const askedPlan = now.generation;
  const plan = await getEntitlements(own.signal);
  if (!current()) return;
  setPlan(askedPlan, plan.ok ? plan.data.tier : 'unresolved');
}

/* A page shown again from the back/forward cache: what it showed may be out of date, and anything still being asked
   belongs to the old showing. Both are dropped, and it asks again. */
export function recheckOnRestore(event: PageTransitionEvent) {
  if (!event.persisted) return;
  forgetSession();
  void checkCustomer();
}

/* The header's Sign out works on every page. The account pages register their own handler when they load (it also
   carries their "signed out" notice), which replaces this one. */
registerSignOut(async () => (await logout()).ok);
