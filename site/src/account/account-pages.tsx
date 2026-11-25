/* Account pages: sign in, create account, account overview, password recovery
   and email verification, over the existing same-origin HTTP contracts.

   Privacy boundaries kept here:
   - Password inputs are uncontrolled and read from the element on submit, so
     a password never becomes a DOM attribute or long-lived component state.
   - A recovery or verification credential arrives only as #token=, is taken
     into memory and removed from the address bar before anything else runs,
     is never rendered or logged, and is dropped once it has been used.
   - Each credential has its own generation. A response that arrives after a
     newer credential replaced it is ignored completely.
   - Nothing is written to browser storage or cookies, and the only state
     carried between pages (a notice, the email just registered) lives in
     memory for this page load. */
import { type FormEvent, type KeyboardEvent, type ReactNode, type RefObject, useCallback, useEffect, useId, useLayoutEffect, useRef, useState } from 'react';
import { Link, Redirect, useLocation } from 'wouter';
import NotFound from '@/pages/not-found';
import * as api from './account-api';
import * as registrationApi from './registration-api';
import { ACCOUNT_PATHS, CHAT_PATH, signInDestination, signInFor } from './account-routes';
import { chatHref, currentSession, markSignedIn, markSignedOut, registerSignOut, reportSession, takeArrival, useCustomerSession } from '@/customer-session';
import { AppearanceControl } from '@/appearance-control';
import { onAuthChange } from '@/auth-signal';
import { SampleGallery } from '@/home/document-showcase';
import './account.css';

/* --- page-lifetime memory ---------------------------------------------------- */

// 'caution': an everyday slip the customer can simply correct (a mistyped password), shown compactly.
type NoticeData = { tone: 'error' | 'success' | 'info' | 'caution'; title: string; body?: ReactNode };

const memory: { email: string; notice: NoticeData | null } = { email: '', notice: null };

function carryNotice(notice: NoticeData) { memory.notice = notice; }
function takeNotice(): NoticeData | null {
  const notice = memory.notice;
  memory.notice = null;
  return notice;
}

const SESSION_ENDED: NoticeData = {
  tone: 'info', title: 'Your session has ended', body: 'Sign in again to continue.',
};

const SIGNED_OUT: NoticeData = {
  tone: 'info', title: 'You’re signed out',
  body: 'Temporary chat works the same whether or not you’re signed in.',
};

/* The header's Sign out (customer-session.ts) signs out through this page's own client. */
registerSignOut(async () => {
  const result = await api.logout();
  if (result.ok) carryNotice(SIGNED_OUT);
  return result.ok;
});

/* --- small helpers ------------------------------------------------------------------ */

const PASSWORD_MIN = 12;
const PASSWORD_MAX = 256;
const EMAIL_MAX = 320;
// The same check the server applies after trimming and lowercasing.
const EMAIL_SHAPE = /^[^@\s]+@[^@\s]+\.[^@\s]+$/;
// V2 mirrors the selected delivery gateway; legacy/login keep EMAIL_SHAPE.
const V2_EMAIL_SHAPE = /^[A-Za-z0-9._%+-]{1,64}@(?:[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?\.)+[A-Za-z]{2,63}$/;
// 32 random bytes in canonical unpadded URL-safe base64: 43 characters whose
// last character carries only four meaningful bits.
const TOKEN_SHAPE = /^[A-Za-z0-9_-]{42}[AEIMQUYcgkosw048]$/;

function normalizedEmail(value: string): string {
  return value.trim().toLowerCase();
}

function emailProblem(value: string): string | null {
  if (!value) return 'Enter your email address.';
  if (value.length > EMAIL_MAX || !EMAIL_SHAPE.test(value)) return 'Enter an email address like name@example.com.';
  return null;
}

// The server counts characters (code points), not UTF-16 units.
function newPasswordProblem(value: string): string | null {
  const length = Array.from(value).length;
  if (!length) return 'Enter a password.';
  if (length < PASSWORD_MIN || length > PASSWORD_MAX) return 'Use 12–256 characters.';
  return null;
}

function waitPhrase(seconds: number | null): string {
  if (!seconds) return 'Wait a few minutes, then try again.';
  const minutes = Math.ceil(seconds / 60);
  return minutes <= 1 ? 'Wait about a minute, then try again.' : `Wait about ${minutes} minutes, then try again.`;
}

const UNREACHABLE: NoticeData = {
  tone: 'error', title: 'Kalillac couldn’t be reached',
  body: 'Check your connection, then try again.',
};

function formatDate(iso: string | null | undefined, withDay: boolean): string | null {
  if (!iso) return null;
  const date = new Date(iso);
  if (Number.isNaN(date.getTime())) return null;
  return new Intl.DateTimeFormat('en-US', withDay
    ? { year: 'numeric', month: 'long', day: 'numeric' }
    : { year: 'numeric', month: 'long' }).format(date);
}

/* --- fragment credentials ------------------------------------------------------- */

/* Takes #token=<credential> into memory and removes every fragment from the
   address bar at once, keeping the same history entry. Returns null for a
   missing or malformed credential; the caller shows one invalid-link state. */
function takeFragmentToken(): string | null {
  const fragment = window.location.hash;
  if (fragment) {
    window.history.replaceState(window.history.state, '', window.location.pathname + window.location.search);
  }
  if (!fragment.startsWith('#token=')) return null;
  const value = fragment.slice('#token='.length);
  return TOKEN_SHAPE.test(value) ? value : null;
}

type Credential = { token: string | null; generation: number };

/* The credential this page is working with. The fragment present on load is
   generation 1; a link opened later in the same tab changes only the
   fragment (no reload), and is taken, scrubbed and given the next generation.
   Generations, not token strings, decide whether a response is still current,
   so even the same link opened twice is two distinct credentials. Scrubbing
   in place never fires hashchange. */
function useCredential(onLaterCredential: (credential: Credential) => void) {
  const [initial] = useState(() => takeFragmentToken());
  const generation = useRef(1);
  const credential = useRef<Credential>({ token: initial, generation: 1 });
  useEffect(() => {
    const handle = () => {
      if (!window.location.hash) return;
      generation.current += 1;
      credential.current = { token: takeFragmentToken(), generation: generation.current };
      onLaterCredential(credential.current);
    };
    window.addEventListener('hashchange', handle);
    return () => window.removeEventListener('hashchange', handle);
  }, [onLaterCredential]);
  const isCurrent = useCallback((taken: Credential) =>
    credential.current.generation === taken.generation && credential.current.token === taken.token, []);
  return { initial, credential, isCurrent };
}

/* --- session -------------------------------------------------------------------------- */

type SessionState = api.SessionResult | { state: 'loading' };

/* --- the account context (Phase 4C.2 fail-closed, dialog and account-request ownership corrections) ---------------
   What the account pages show for an account, and every request they make for it, belongs to ONE account context:
   the account the latest session answer (GET /me) established, by its id, and an epoch that advances whenever that
   stops being certain (a new session read, the start of a check, another window's sign-in or sign-out).

   Three rules hold for every account read (plan, billing, security, files, Premium) and every account action:

     A. Ownership. The request names the account it is made for (X-Kalillac-Account, account-api.ts). The server
        compares it with the account of the session the request actually presents and refuses another one with
        409 account_changed, doing nothing. A request is never made for an account the page cannot name.
     B. Latest context. An answer is used only if the context it was asked in is still the current one. Anything
        else is dropped silently: it fills nothing, restores nothing, replaces nothing (not even with an error) and
        enables nothing. Whatever superseded it reads again for the new context, or the page is replaced.
     C. Fail closed. 409 account_changed means the browser's session is no longer the account shown: the page is
        covered and asks again who is signed in, exactly as after a notice. Without an established account id, the
        page's account sections are unavailable rather than read.

   While a check is unresolved (after a return to view, a restore from the back/forward cache, another window's
   sign-in or sign-out, or an account_changed answer):

     * nothing the account owns is rendered, reachable or read out: account.css hides the pages' content under the
       mark below and says that the account is being checked;
     * every account dialog is closed at once, here, not by the style sheet: a modal dialog lives in the browser's
       top layer and stays visible, focusable and announced whatever its page looks like. Each dialog registers how
       to withdraw itself (onAccountWithdrawal): it closes, forgets what was typed or chosen in it, and drops every
       answer it was waiting for;
     * focus leaves the covered content for the status line;
     * no account request is sent (accountCall), however it was triggered: a rule of the code, not of what is seen.

   The same account confirmed: a new context; the page is shown again with its dialogs closed, and its sections are
   read again for that context before anything in them is shown as current. Anything else (another account, signed
   out, no reliable answer): the page is replaced by what belongs to that answer, and the cover is lifted only once
   that has rendered, so the earlier account is never on screen again in between. */
const accountCheck = {
  epoch: 0,                          // Advances whenever what was asked for the account stops counting.
  account: null as string | null,    // The account the current context belongs to (its id), or none.
  owners: new Set<object>(),         // The session checks in progress; the cover stays while there is one.
};
const accountWithdrawals = new Set<() => void>();
const accountChanges = new Set<() => void>();
let focusBeforeCheck: HTMLElement | null = null;   // Where focus belongs if the same account is confirmed.
let dialogWithdrawn = false;
const COVERED_CONTENT = '.acct-body, .premium-status';

function accountCheckPending(): boolean {
  return accountCheck.owners.size > 0;
}

/* A dialog (or anything else outside the covered content) registers how it withdraws itself. */
function onAccountWithdrawal(withdraw: () => void): () => void {
  accountWithdrawals.add(withdraw);
  return () => { accountWithdrawals.delete(withdraw); };
}

/* A dialog that was open when the check began says where focus belongs once the page is shown again (the control
   that opened it). */
function dialogWithdrawnFrom(opener: HTMLElement | null) {
  dialogWithdrawn = true;
  if (!focusBeforeCheck && opener) focusBeforeCheck = opener;
}

/* What was asked or shown for the account until now no longer counts, and no account is established. */
function supersedeAccountWork() {
  accountCheck.epoch += 1;
  accountCheck.account = null;
}

/* A session answer has named the account (or named none): a new context, for that account only. */
function establishAccount(id: string | null) {
  accountCheck.epoch += 1;
  accountCheck.account = id;
}

function beginAccountCheck(owner: object) {
  supersedeAccountWork();
  accountCheck.owners.add(owner);
  dialogWithdrawn = false;
  accountWithdrawals.forEach((withdraw) => withdraw());       // Dialogs close now, in this same task.
  document.documentElement.setAttribute('data-account-check', 'pending');
  // Focus does not stay on something that is no longer shown: from a dialog that has just closed, or from the
  // covered page (where a closed dialog returns it), it moves to the status line, which says what is happening.
  const active = document.activeElement instanceof HTMLElement ? document.activeElement : null;
  const covered = !!active && !!active.closest(COVERED_CONTENT);
  if (covered && !focusBeforeCheck) focusBeforeCheck = active;
  if (covered || dialogWithdrawn) {
    const status = document.querySelector<HTMLElement>('.acct-check');
    if (status) status.focus({ preventScroll: true });
    else if (covered && active) active.blur();
  }
}

/* `same`: the server named the account the page already showed, so focus may go back where it was. */
function endAccountCheck(owner: object, same: boolean) {
  if (!accountCheck.owners.delete(owner) || accountCheck.owners.size > 0) return;
  document.documentElement.removeAttribute('data-account-check');
  const back = focusBeforeCheck;
  focusBeforeCheck = null;
  const active = document.activeElement;
  if (same && back && back.isConnected && (!active || active === document.body || active.classList.contains('acct-check'))) {
    back.focus({ preventScroll: true });
  }
}

/* The context a request is asked in, and whether it is still the current one when its answer arrives. */
type AccountContext = { epoch: number; account: string | null; generation: number };

function accountContext(): AccountContext {
  return { epoch: accountCheck.epoch, account: accountCheck.account, generation: currentSession().generation };
}

function stillCurrent(context: AccountContext): boolean {
  return context.epoch === accountCheck.epoch && context.generation === currentSession().generation
    && !accountCheckPending();
}

const NO_ACCOUNT: api.ApiError = { ok: false, status: 0, code: null, retryAfter: null };

/* Every account read and action of these pages (rules A, B and C above). Returns the answer, or null when it must
   not be used (a check is pending, the context was superseded, or the server said the account changed): the caller
   then does nothing at all. Without an established account nothing is sent, and the caller sees a failure. */
async function accountCall<T>(call: (account: string) => Promise<api.ApiResult<T>>): Promise<api.ApiResult<T> | null> {
  if (accountCheckPending()) return null;
  const context = accountContext();
  if (context.account === null) return NO_ACCOUNT;
  const result = await call(context.account);
  if (!stillCurrent(context)) return null;
  if (!result.ok && result.status === 409 && result.code === api.ACCOUNT_CHANGED) {
    accountChanges.forEach((changed) => changed());
    return null;
  }
  return result;
}

/* Two answers name the same account: by id (both named one), or, from a server that names none, by address. */
function sameAccount(a: api.AccountUser, b: api.AccountUser): boolean {
  return a.id !== null || b.id !== null ? a.id === b.id : a.email === b.email;
}

function useSession() {
  const [session, setSession] = useState<SessionState>({ state: 'loading' });
  // The account context the shown session belongs to: a new value whenever a session answer establishes one, so
  // the page's sections are read again for it (and only for it).
  const [context, setContext] = useState(0);
  const shown = useRef<SessionState>(session);
  shown.current = session;
  const alive = useRef(true);
  // Only the latest check may change anything: a newer one, or another window's sign-in or sign-out, supersedes it.
  const latest = useRef(0);
  // This page's part in the account check (several pages' checks may overlap; the cover stays while any is open).
  const owner = useRef<object>({}).current;
  // What replaces covered content is rendered first; only then is the cover lifted (before the browser paints).
  const uncoverOnRender = useRef(false);
  useLayoutEffect(() => {
    if (!uncoverOnRender.current) return;
    uncoverOnRender.current = false;
    endAccountCheck(owner, false);
  }, [session, owner]);
  const replace = useCallback((next: SessionState) => {
    uncoverOnRender.current = true;
    setSession(next);                  // Always a new object, so this always renders (and then uncovers).
  }, []);
  const show = useCallback((result: api.SessionResult) => {
    if (result.state === 'signed-in') establishAccount(result.user.id);
    setContext(accountCheck.epoch);
    setSession(result);
  }, []);
  const load = useCallback(async () => {
    const mine = ++latest.current;
    supersedeAccountWork();
    replace({ state: 'loading' });
    // The header learns the answer too (memory only), tied to the session generation it was asked in, so an answer
    // overtaken by a sign-in or sign-out is dropped (customer-session.ts).
    const asked = currentSession().generation;
    const result = await api.getSession();
    if (mine !== latest.current) return;
    reportSession(asked, result.state === 'signed-in' ? 'signed-in' : result.state === 'signed-out' ? 'signed-out' : 'unresolved',
      result.state === 'signed-in' ? result.user.email : null);
    if (alive.current) show(result);
  }, [replace, show]);
  useEffect(() => {
    alive.current = true;
    void load();
    // Another window signed in or out (auth-signal.ts): nothing this page shows about the account stays, any answer
    // still on its way is dropped, and the page asks the server again; only that answer is shown. An account's page
    // is covered and its dialogs closed in this same task, before the page has rendered anything else.
    const stop = onAuthChange(() => {
      latest.current += 1;
      if (shown.current.state === 'signed-in') beginAccountCheck(owner);
      else supersedeAccountWork();
      replace({ state: 'loading' });
    }, () => void load());
    // Back into view, restored from the back/forward cache (also in a browser that cannot hear the notice), or told
    // by the server that the browser's session is no longer this page's account: what the page shows is covered at
    // once and shown again only if the server names the same account. Another account reads everything again;
    // signed out, unavailable, a failure or an unexpected answer leaves the page's neutral state (sign-in, or the
    // page's Try again), never the earlier account's details. Every such check supersedes the ones before it: only
    // the latest answer is used. A page still waiting for its first session answer asks again instead (that answer
    // may predate the change), and only the new answer counts.
    let wasHidden = document.visibilityState === 'hidden';
    const recheck = async () => {
      const before = shown.current;
      if (before.state === 'loading') { void load(); return; }
      if (before.state !== 'signed-in') return;
      const mine = ++latest.current;
      beginAccountCheck(owner);
      const asked = currentSession().generation;
      const result = await api.getSession();
      if (mine !== latest.current) return;           // Superseded: the newer check decides (and uncovers).
      reportSession(asked, result.state === 'signed-in' ? 'signed-in' : result.state === 'signed-out' ? 'signed-out' : 'unresolved',
        result.state === 'signed-in' ? result.user.email : null);
      if (!alive.current) return;                    // Left meanwhile: leaving lifted the cover.
      if (result.state === 'signed-in' && sameAccount(result.user, before.user)) {
        // The same account: a new context. Its page comes back with what the server says now (its name too), and
        // its sections are read again for this context before they show anything as current.
        show(result);
        endAccountCheck(owner, true);
        return;
      }
      if (result.state === 'signed-in') { void load(); return; }
      replace(result);
    };
    const onVisibility = () => {
      if (document.visibilityState === 'hidden') { wasHidden = true; return; }
      if (!wasHidden) return;
      wasHidden = false;
      void recheck();
    };
    const onShow = (event: PageTransitionEvent) => { if (event.persisted) void recheck(); };
    const changed = () => { void recheck(); };
    document.addEventListener('visibilitychange', onVisibility);
    window.addEventListener('pageshow', onShow);
    accountChanges.add(changed);
    return () => {
      alive.current = false;
      stop();
      document.removeEventListener('visibilitychange', onVisibility);
      window.removeEventListener('pageshow', onShow);
      accountChanges.delete(changed);
      endAccountCheck(owner, false);
    };
  }, [load, replace, show, owner]);
  return { session, context, reload: load, setSession };
}

/* Moves focus to an element once it has rendered (a notice or a heading). */
function useFocusOn<T extends HTMLElement>(): [RefObject<T | null>, () => void] {
  const ref = useRef<T | null>(null);
  const [request, setRequest] = useState(0);
  useEffect(() => {
    if (request) ref.current?.focus({ preventScroll: false });
  }, [request]);
  return [ref, useCallback(() => setRequest(n => n + 1), [])];
}

/* --- building blocks -------------------------------------------------------------------------- */

// The first account page rendered in this page load keeps the browser's own
// initial focus; later in-app navigation moves focus to the new page heading.
let firstAccountPage = true;

/* A short, route-specific assurance beside (or, on small screens, below) the
   task: only what this journey needs to know, stated as current fact. */
type Note = { title: string; body: string };

const NOTE_SIGN_IN: Note = {
  title: 'Private by default',
  body: 'Temporary chat remains available without an account. Signing in doesn’t attach the conversation you already have open.',
};
const NOTE_CREATE: Note = {
  title: 'Before you create one',
  body: 'Creating an account doesn’t attach the conversation you already have open, and temporary chat remains available. You decide what becomes part of your account.',
};
const NOTE_RECOVERY: Note = {
  title: 'About reset links',
  body: 'We never confirm whether an address has an account. Reset links work once and expire after 30 minutes.',
};
const NOTE_RECOVERY_CONFIRM: Note = {
  title: 'After the reset',
  body: 'Every device signed in to this account is signed out. Resetting doesn’t sign you in; you sign in with the new password.',
};
const NOTE_VERIFY: Note = {
  title: 'About verification',
  body: 'Verification confirms you can receive email at your account address. It doesn’t sign you in or change your password. Links expire after 24 hours.',
};
const NOTE_OVERVIEW: Note = {
  title: 'Your account and temporary chat',
  body: 'Your account currently holds your sign-in email, display name, verification status, plan and billing settings. Temporary chat remains available, and you decide what becomes part of your account.',
};

/* After the first account page, each page's heading takes focus when it opens (the page changed without a load). */
function usePageHeading() {
  const heading = useRef<HTMLHeadingElement>(null);
  useEffect(() => {
    if (firstAccountPage) { firstAccountPage = false; return; }
    heading.current?.focus({ preventScroll: true });
  }, []);
  return heading;
}

function AccountLayout({ title, lede, children, note, wide = false }:
    { title: string; lede?: ReactNode; children: ReactNode; note: Note; wide?: boolean }) {
  const heading = usePageHeading();
  const noteId = useId();
  return (
    <main className={wide ? 'acct acct-wide' : 'acct acct-focus'} id="main">
      <div className={wide ? 'acct-frame acct-frame-wide' : 'acct-frame'}>
        <div className={wide ? 'acct-surface acct-surface-wide' : 'acct-surface'}>
          <div className="acct-primary">
            <div className="acct-head">
              <span className="eyebrow">Account</span>
              <h1 className="acct-title" id="acct-title" ref={heading} tabIndex={-1}>{title}</h1>
              {lede && <p className="acct-lede">{lede}</p>}
            </div>
            <p className="acct-check" role="status" tabIndex={-1}>Checking which account is signed in…</p>
            <div className="acct-body">{children}</div>
          </div>
          {!wide && (
            <aside className="acct-aside" aria-labelledby={noteId}>
              <div className="acct-aside-note">
                <h2 id={noteId}>{note.title}</h2>
                <p>{note.body}</p>
              </div>
            </aside>
          )}
        </div>
      </div>
    </main>
  );
}

const Notice = ({ notice, focusRef }: { notice: NoticeData; focusRef?: RefObject<HTMLDivElement | null> }) => {
  const id = useId();
  return (
    <div className={`acct-notice acct-notice-${notice.tone}`} role="group" aria-labelledby={id}
         tabIndex={-1} ref={focusRef} data-testid="account-notice">
      {notice.tone === 'caution' && (
        <svg className="acct-notice-icon" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth={2}
             strokeLinecap="round" strokeLinejoin="round" aria-hidden="true" focusable="false">
          <circle cx="12" cy="12" r="9"/><path d="M12 7.5v5.5"/><path d="M12 16.5v.01"/>
        </svg>
      )}
      <div className="acct-notice-copy">
        <p className="acct-notice-title" id={id}>{notice.title}</p>
        {notice.body && <div className="acct-notice-body">{notice.body}</div>}
      </div>
    </div>
  );
};

type FieldProps = {
  id: string; label: string; kind: 'email' | 'password'; autoComplete: string;
  inputRef: RefObject<HTMLInputElement | null>; error?: string | null; hint?: string;
};

function Field({ id, label, kind, autoComplete, inputRef, error, hint }: FieldProps) {
  const [shown, setShown] = useState(false);
  const describedBy = [hint ? `${id}-hint` : '', `${id}-error`].filter(Boolean).join(' ');
  return (
    <div className="acct-field">
      <div className="acct-label-row">
        <label htmlFor={id}>{label}</label>
        {hint && <span className="acct-hint" id={`${id}-hint`}>{hint}</span>}
      </div>
      <div className={`acct-input${kind === 'password' ? ' acct-input-password' : ''}`}>
        <input
          id={id} ref={inputRef} name={id}
          type={kind === 'password' && !shown ? 'password' : kind === 'password' ? 'text' : 'email'}
          autoComplete={autoComplete} spellCheck={false} autoCapitalize="none" autoCorrect="off"
          inputMode={kind === 'email' ? 'email' : undefined}
          aria-invalid={error ? true : undefined} aria-describedby={describedBy}
        />
        {kind === 'password' && (
          <button type="button" className="acct-reveal" aria-controls={id} aria-pressed={shown}
                  onClick={() => setShown(!shown)}>
            {shown ? 'Hide' : 'Show'}<span className="sr-only"> password</span>
          </button>
        )}
      </div>
      <p className="acct-error" id={`${id}-error`}>{error ?? ''}</p>
    </div>
  );
}

/* Pending buttons stay focusable (no native disabled, so keyboard focus is
   not lost) but are marked aria-disabled; the pending guard ignores every
   activation until the request ends. */
function Spinner() {
  return <span className="acct-spinner" aria-hidden="true" />;
}

function SubmitButton({ pending, idle, busy }: { pending: boolean; idle: string; busy: string }) {
  return (
    <button type="submit" className="acct-button acct-button-primary" aria-disabled={pending || undefined}
            data-pending={pending || undefined}>
      {pending && <Spinner />}{pending ? busy : idle}
    </button>
  );
}

/* The control that has focus as a dialog opens (the one that opened it), if any. */
function focusedControl(): HTMLElement | null {
  const active = document.activeElement;
  return active instanceof HTMLElement && active !== document.body ? active : null;
}

/* A destructive action is confirmed in a modal dialog (the design system's standard). The native <dialog>
   supplies the focus trap, Escape and the inert page behind it; focus starts on Cancel, the safe choice, and
   returns to the control that opened the dialog when it closes. Opening it does nothing: only the confirm
   button acts, once (its pending guard is the caller's).

   When the account is being confirmed (the account check, above) the dialog withdraws itself at once: it closes,
   whatever it was waiting for, and `onWithdraw` lets its owner forget what it was about. It does not open, and its
   buttons do nothing, while that confirmation is unresolved. */
function ConfirmDialog({ open, title, children, confirmLabel, busyLabel, pending, error, onConfirm, onCancel, onWithdraw, testid }: {
  open: boolean; title: string; children: ReactNode; confirmLabel: string; busyLabel: string; pending: boolean;
  error: NoticeData | null; onConfirm: () => void; onCancel: () => void; onWithdraw: () => void; testid: string;
}) {
  const dialog = useRef<HTMLDialogElement>(null);
  const titleId = useId();
  const textId = useId();
  const opener = useRef<HTMLElement | null>(null);
  useEffect(() => {
    const element = dialog.current;
    if (!element) return;
    if (open && !element.open) {
      if (accountCheckPending()) return;
      opener.current = focusedControl();
      element.showModal();
    } else if (!open && element.open) element.close();
  }, [open]);
  const withdrawn = useRef(onWithdraw);
  withdrawn.current = onWithdraw;
  useEffect(() => onAccountWithdrawal(() => {
    if (dialog.current?.open) {
      dialog.current.close();
      dialogWithdrawnFrom(opener.current);
    }
    withdrawn.current();
  }), []);
  const cancel = () => { if (!pending) onCancel(); };
  const confirm = () => { if (!accountCheckPending()) onConfirm(); };
  return (
    <dialog ref={dialog} className="k-dialog" aria-labelledby={titleId} aria-describedby={textId} data-testid={testid}
            onCancel={(event) => { event.preventDefault(); cancel(); }}
            onClick={(event) => { if (event.target === dialog.current) cancel(); }}>
      <div className="k-dialog-surface">
        <span className="k-dialog-mark" aria-hidden="true">
          <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth={1.9} strokeLinecap="round" strokeLinejoin="round" focusable="false">
            <path d="M4 7h16"/><path d="M9 7V5a1 1 0 0 1 1-1h4a1 1 0 0 1 1 1v2"/><path d="M6 7l1 12a2 2 0 0 0 2 2h6a2 2 0 0 0 2-2l1-12"/><path d="M10 11v6"/><path d="M14 11v6"/>
          </svg>
        </span>
        <h2 className="k-dialog-title" id={titleId}>{title}</h2>
        <div className="k-dialog-text" id={textId}>{children}</div>
        {error && (
          <div className="k-dialog-error" role="alert" data-testid={`${testid}-error`}>
            <strong>{error.title}</strong>{error.body && <> {error.body}</>}
          </div>
        )}
        <div className="k-dialog-actions">
          <button type="button" className="acct-button acct-button-secondary" onClick={cancel}
                  aria-disabled={pending || undefined} data-testid="button-cancel-delete-file">Cancel</button>
          <button type="button" className="acct-button acct-button-destructive" onClick={confirm}
                  aria-disabled={pending || undefined} data-testid="button-confirm-delete-file">
            {pending && <Spinner />}{pending ? busyLabel : confirmLabel}
          </button>
        </div>
      </div>
    </dialog>
  );
}

/* --- profile (Phase 4C.2) ------------------------------------------------------------------------------------
   The display name is how Kalillac greets the customer. It is changed in a modal dialog (the native <dialog>:
   focus trap, Escape, the inert page behind): the current name to start from, another generated name on request
   (filled into the field, never saved by itself), then Save or Cancel. Cancel, Escape and the backdrop close it
   without any request. The server decides what is valid (kalillac_accounts/profile_names.py); this only says
   sooner what it would refuse. A name is always rendered as text, isolated for direction (<bdi>). */
const ZWNJ = String.fromCharCode(0x200c);
const ZWJ = String.fromCharCode(0x200d);
const NAME_CHARACTERS = /^[\p{L}\p{M}\p{Nd} '’._-]+$/u;
const NAME_PROBLEMS: Record<string, string> = {
  display_name_required: 'Enter a display name.',
  display_name_length: `Use ${api.DISPLAY_NAME_MAX} characters or fewer.`,
  display_name_characters: 'Use letters, numbers and spaces. A hyphen, apostrophe, full stop or underscore can join words.',
};

function normalizedName(value: string): string {
  return value.normalize('NFC').trim().split(' ').filter(Boolean).join(' ');
}

function nameProblem(value: string): string | null {
  const name = normalizedName(value);
  if (!name) return NAME_PROBLEMS.display_name_required;
  if ([...name].length > api.DISPLAY_NAME_MAX) return NAME_PROBLEMS.display_name_length;
  if (!NAME_CHARACTERS.test(name.split(ZWNJ).join('').split(ZWJ).join(''))) return NAME_PROBLEMS.display_name_characters;
  return null;
}

function ProfileDialog({ open, current, onClose, onSaved, onSessionEnded, opener }: {
  open: boolean; current: string | null; onClose: () => void; onSaved: (name: string) => void;
  onSessionEnded: () => void; opener: RefObject<HTMLElement | null>;
}) {
  const dialog = useRef<HTMLDialogElement>(null);
  const input = useRef<HTMLInputElement>(null);
  const titleId = useId();
  const textId = useId();
  const fieldId = useId();
  // Uncontrolled, as every field on these pages: React never mirrors what is typed into an attribute.
  const [error, setError] = useState<string | null>(null);
  const [problem, setProblem] = useState<NoticeData | null>(null);
  const [status, setStatus] = useState('');
  const save = usePendingGuard();
  // A suggestion belongs to the moment it was asked for: this opening of the dialog, this version of the field and
  // this session. Closing (Cancel, Escape, the backdrop, Save), reopening, typing, another suggestion, leaving the
  // page and a change of account each move one of them on, so an answer that arrives later changes nothing: not the
  // field, not the notes, not the button. A suggestion is only ever put in the field; it never saves itself.
  const opening = useRef(0);
  const fieldRevision = useRef(0);
  const suggestionAsked = useRef(0);     // The latest suggestion request's number.
  const suggestionPending = useRef(0);   // That number while it is still awaited and wanted, else 0.
  const [suggesting, setSuggesting] = useState(false);
  const dropSuggestion = useCallback(() => {
    suggestionAsked.current += 1;
    suggestionPending.current = 0;
    setSuggesting(false);
  }, []);
  useEffect(() => () => { opening.current += 1; suggestionAsked.current += 1; }, []);
  // The account is being confirmed (the account check, above): the dialog withdraws itself at once. It closes even
  // while a save is pending; the name typed or suggested in it is forgotten; and no answer to a save or a suggestion
  // asked from it is used (each belongs to the opening that has just ended). Nothing typed here for one account can
  // be shown to, or saved for, another: every opening starts again from the name the server gave for the session.
  const closed = useRef(onClose);
  closed.current = onClose;
  useEffect(() => onAccountWithdrawal(() => {
    opening.current += 1;
    fieldRevision.current += 1;
    dropSuggestion();
    const element = dialog.current;
    if (element?.open) {
      element.close();
      dialogWithdrawnFrom(opener.current);
    }
    if (input.current) input.current.value = '';
    closed.current();
  }), [dropSuggestion, opener]);
  useEffect(() => {
    const element = dialog.current;
    if (!element) return;
    if (open && !element.open) {
      if (accountCheckPending()) return;                 // Never opened while the account is being confirmed.
      opening.current += 1;
      dropSuggestion();
      // Every opening starts from the saved name, with nothing left over from a previous one.
      if (input.current) input.current.value = current ?? '';
      fieldRevision.current += 1;
      setError(null);
      setProblem(null);
      setStatus('');
      element.showModal();
      // At once, not a frame later: a quick Tab must never be pulled back to the field.
      input.current?.focus();
      input.current?.select();
    } else if (!open && element.open) {
      opening.current += 1;
      dropSuggestion();
      element.close();
    }
  }, [open, current, dropSuggestion]);
  const close = () => { if (!save.pending) onClose(); };

  const submit = (event: FormEvent) => {
    event.preventDefault();
    if (accountCheckPending()) return;                   // The account is being confirmed: nothing is saved.
    const value = input.current?.value ?? '';
    const found = nameProblem(value);
    if (found) {
      setError(found);
      input.current?.focus();
      return;
    }
    dropSuggestion();                                    // Saving what is in the field: no suggestion may replace it.
    void save.run(async () => {
      const asked = currentSession().generation;
      const openedAs = opening.current;
      setProblem(null);
      const result = await accountCall((account) => api.updateProfile(normalizedName(value), account));
      // Signed out, or in as someone else, meanwhile, or the account was confirmed again since: the answer belongs
      // to a session, or to an opening of this dialog, that this page no longer shows.
      if (!result || asked !== currentSession().generation || openedAs !== opening.current) return;
      if (result.ok) { onSaved(result.data); return; }
      if (result.status === 401) { onSessionEnded(); return; }
      if (result.status === 422 && result.code && NAME_PROBLEMS[result.code]) {
        setError(NAME_PROBLEMS[result.code]);
        input.current?.focus();
        return;
      }
      setProblem(result.status === 429
        ? { tone: 'error', title: 'Too many changes', body: waitPhrase(result.retryAfter) }
        : { tone: 'error', title: 'Your profile couldn’t be saved.', body: 'Check your connection, then try again.' });
    });
  };

  const requestSuggestion = async () => {
    if (save.pending || suggestionPending.current || accountCheckPending()) return;
    const ticket = ++suggestionAsked.current;
    const asked = { opening: opening.current, revision: fieldRevision.current, session: currentSession().generation };
    suggestionPending.current = ticket;
    setSuggesting(true);
    setProblem(null);
    const result = await accountCall((account) => api.getNameSuggestion(account));
    // Only the answer to the latest request, for this opening, an untouched field and the same session, with no
    // confirmation of the account begun since it was asked.
    if (!result || ticket !== suggestionAsked.current || suggestionPending.current !== ticket || asked.opening !== opening.current
        || asked.revision !== fieldRevision.current || asked.session !== currentSession().generation) return;
    suggestionPending.current = 0;
    setSuggesting(false);
    if (result.ok) {
      if (input.current) input.current.value = result.data;
      fieldRevision.current += 1;
      setError(null);
      setStatus(`Suggested name: ${result.data}. It isn’t saved until you choose Save.`);
      input.current?.focus();
      return;
    }
    if (result.status === 401) { onSessionEnded(); return; }
    setProblem(result.status === 429
      ? { tone: 'error', title: 'Too many suggestions', body: waitPhrase(result.retryAfter) }
      : { tone: 'error', title: 'A suggestion couldn’t be loaded.', body: 'Check your connection, then try again.' });
  };

  return (
    <dialog ref={dialog} className="k-dialog acct-profile-dialog" aria-labelledby={titleId} aria-describedby={textId}
            data-testid="profile-dialog" onCancel={(event) => { event.preventDefault(); close(); }}
            onClick={(event) => { if (event.target === dialog.current) close(); }}>
      <form className="k-dialog-surface" onSubmit={submit} noValidate>
        <span className="k-dialog-mark k-dialog-mark-profile" aria-hidden="true">
          <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth={1.9} strokeLinecap="round" strokeLinejoin="round" focusable="false">
            <circle cx="12" cy="8.5" r="3.5"/><path d="M5 20c.9-3.6 3.7-5.5 7-5.5s6.1 1.9 7 5.5"/>
          </svg>
        </span>
        <h2 className="k-dialog-title" id={titleId}>Update your profile</h2>
        <p className="k-dialog-text" id={textId}>
          Your display name isn’t public. Kalillac uses it to greet you. It isn’t used to sign in, and a real name is optional.
        </p>
        <div className="acct-field acct-profile-field">
          <div className="acct-label-row">
            <label htmlFor={fieldId}>Display name</label>
            <span className="acct-hint" id={`${fieldId}-hint`}>Up to {api.DISPLAY_NAME_MAX} characters</span>
          </div>
          <div className="acct-input">
            <input id={fieldId} ref={input} name="display_name" type="text" dir="auto"
                   autoComplete="nickname" spellCheck={false} maxLength={api.DISPLAY_NAME_MAX * 2}
                   aria-invalid={error ? true : undefined} aria-describedby={`${fieldId}-hint ${fieldId}-error`}
                   onInput={() => { fieldRevision.current += 1; dropSuggestion(); setError(null); setStatus(''); }}
                   data-testid="input-display-name" />
          </div>
          <p className="acct-error" id={`${fieldId}-error`} data-testid="profile-name-error">{error ?? ''}</p>
        </div>
        <button type="button" className="acct-text-button acct-profile-suggest" onClick={() => void requestSuggestion()}
                aria-disabled={save.pending || suggesting || undefined} data-testid="button-suggest-name">
          {suggesting ? 'Suggesting…' : 'Suggest another name'}
        </button>
        <p className="acct-profile-status" role="status" data-testid="profile-suggestion-status">{status}</p>
        {problem && (
          <div className="k-dialog-error" role="alert" data-testid="profile-dialog-error">
            <strong>{problem.title}</strong>{problem.body && <> {problem.body}</>}
          </div>
        )}
        <div className="k-dialog-actions">
          <button type="button" className="acct-button acct-button-secondary" onClick={close}
                  aria-disabled={save.pending || undefined} data-testid="button-cancel-profile">Cancel</button>
          <button type="submit" className="acct-button acct-button-primary" aria-disabled={save.pending || undefined}
                  data-pending={save.pending || undefined} data-testid="button-save-profile">
            {save.pending && <Spinner />}{save.pending ? 'Saving…' : 'Save'}
          </button>
        </div>
      </form>
    </dialog>
  );
}

function Pending({ label }: { label: string }) {
  return <p className="acct-quiet" role="status"><Spinner />{label}</p>;
}

type UnavailableFeature = 'accounts' | 'recovery' | 'verification';

/* The feature is switched off on this server: the page says so in its heading
   and offers the one thing that works, instead of a form that can only fail. */
function UnavailablePage({ feature = 'accounts', note, retry }: { feature?: UnavailableFeature; note: Note; retry?: () => void }) {
  const title = feature === 'accounts' ? 'Accounts aren’t available here yet'
    : feature === 'recovery' ? 'Password reset isn’t available right now'
      : 'Email verification isn’t available right now';
  return (
    <AccountLayout title={title} note={note}>
      <div className="acct-state acct-state-unavailable" data-testid="account-unavailable" role={retry ? 'alert' : undefined}>
        <p>Kalillac works without an account. Temporary chat remains available.</p>
        <div className="acct-actions"><a className="acct-button acct-button-primary" href="/#chat">Start a private session</a></div>
        {retry && <div data-testid="registration-unavailable">
          <p>Registration availability could not be confirmed.</p>
          <button type="button" className="acct-button acct-button-secondary" onClick={retry}>Try again</button>
        </div>}
      </div>
    </AccountLayout>
  );
}

function Unreachable({ onRetry }: { onRetry: () => void }) {
  return (
    <div className="acct-state acct-state-problem" data-testid="account-unreachable">
      <p className="acct-state-title">Your account details couldn’t be loaded.</p>
      <p>Check your connection, then try again.</p>
      <div className="acct-actions">
        <button type="button" className="acct-button acct-button-secondary" onClick={onRetry}>Try again</button>
      </div>
    </div>
  );
}

function usePendingGuard() {
  const busy = useRef(false);
  const [pending, setPending] = useState(false);
  const run = useCallback(async (work: () => Promise<void>) => {
    if (busy.current) return;
    busy.current = true;
    setPending(true);
    try { await work(); } finally { busy.current = false; setPending(false); }
  }, []);
  return { pending, run };
}

function focusFirstInvalid(entries: [string | null | undefined, RefObject<HTMLInputElement | null>][]) {
  for (const [problem, ref] of entries) {
    if (problem) { ref.current?.focus(); return; }
  }
}

/* --- sign in ----------------------------------------------------------------------------------------- */

/* After signing in: the page that asked for it (an account page, kept in ?next=), otherwise the chat. The chat is
   its own page (/app/), so it is a full load; an account page stays in this app. */
function useAfterSignIn() {
  const [, navigate] = useLocation();
  const [destination] = useState(() => signInDestination(window.location.search));
  return useCallback((replace: boolean) => {
    if (destination.startsWith('/account')) { navigate(destination, { replace }); return; }
    if (replace) window.location.replace(destination);
    else window.location.assign(destination);
  }, [destination, navigate]);
}

function SignInPage() {
  const goOn = useAfterSignIn();
  const { session, reload, setSession } = useSession();
  const [notice, setNotice] = useState<NoticeData | null>(() => takeNotice());
  const [errors, setErrors] = useState<{ email?: string | null; password?: string | null }>({});
  const [noticeRef, focusNotice] = useFocusOn<HTMLDivElement>();
  const emailRef = useRef<HTMLInputElement>(null);
  const passwordRef = useRef<HTMLInputElement>(null);
  const { pending, run } = usePendingGuard();

  useEffect(() => {
    if (session.state === 'signed-in') goOn(true);
  }, [session, goOn]);
  useEffect(() => {
    if (session.state === 'signed-out' && emailRef.current && memory.email && !emailRef.current.value) {
      emailRef.current.value = memory.email;
    }
  }, [session]);

  const submit = (event: FormEvent) => {
    event.preventDefault();
    void run(async () => {
      const email = normalizedEmail(emailRef.current?.value ?? '');
      const password = passwordRef.current?.value ?? '';
      const problems = { email: emailProblem(email), password: password ? null : 'Enter your password.' };
      setErrors(problems);
      if (problems.email || problems.password) {
        focusFirstInvalid([[problems.email, emailRef], [problems.password, passwordRef]]);
        return;
      }
      const result = await api.login(email, password);
      if (result.ok) {
        if (passwordRef.current) passwordRef.current.value = '';
        memory.email = '';
        markSignedIn();
        goOn(false);
        return;
      }
      if (result.status === 404) { setSession({ state: 'unavailable' }); return; }
      if (result.status === 422 && result.code === 'invalid_email') {
        setErrors({ email: 'Enter an email address like name@example.com.' });
        emailRef.current?.focus();
        return;
      }
      setNotice(result.status === 401 && result.code === 'invalid_credentials'
        ? { tone: 'caution', title: 'That email and password don’t match',
            body: 'Check both and try again. If you’ve forgotten your password, you can reset it.' }
        : result.status === 429
          ? { tone: 'error', title: 'Too many sign-in attempts', body: waitPhrase(result.retryAfter) }
          : UNREACHABLE);
      focusNotice();
    });
  };

  let body: ReactNode;
  if (session.state === 'loading' || session.state === 'signed-in') body = <Pending label="Checking your account…" />;
  else if (session.state === 'unavailable') return <UnavailablePage note={NOTE_SIGN_IN} />;
  else if (session.state === 'error') body = <Unreachable onRetry={() => void reload()} />;
  else body = (
    <>
      {notice && <Notice notice={notice} focusRef={noticeRef} />}
      <form className="acct-form" onSubmit={submit} noValidate aria-labelledby="acct-title">
        <Field id="email" label="Email" kind="email" autoComplete="email" inputRef={emailRef} error={errors.email} />
        <Field id="password" label="Password" kind="password" autoComplete="current-password"
               inputRef={passwordRef} error={errors.password} />
        <div className="acct-actions acct-actions-form">
          <SubmitButton pending={pending} idle="Sign in" busy="Signing in…" />
          <Link href={ACCOUNT_PATHS.recovery} className="acct-link" data-testid="link-forgot-password">Forgot password?</Link>
        </div>
      </form>
      <div className="acct-alternatives">
        <p>New to Kalillac? <Link href={ACCOUNT_PATHS.create} className="acct-link" data-testid="link-create-account">Create an account</Link></p>
        <p><a href="/#chat" className="acct-link acct-link-quiet" data-testid="link-continue-private">Continue without an account</a></p>
      </div>
    </>
  );

  return (
    <AccountLayout title="Sign in to Kalillac" note={NOTE_SIGN_IN}
                   lede="An account is optional. You can still use a private session without one.">
      {body}
    </AccountLayout>
  );
}

/* --- create account ------------------------------------------------------------------------------------- */

function CreateAccountPage({ verifyContract }: { verifyContract: () => Promise<boolean> }) {
  const [, navigate] = useLocation();
  const { session, reload, setSession } = useSession();
  const [created, setCreated] = useState(false);
  const [notice, setNotice] = useState<NoticeData | null>(null);
  const [errors, setErrors] = useState<{ email?: string | null; password?: string | null; confirm?: string | null }>({});
  const [noticeRef, focusNotice] = useFocusOn<HTMLDivElement>();
  const [doneRef, focusDone] = useFocusOn<HTMLDivElement>();
  const emailRef = useRef<HTMLInputElement>(null);
  const passwordRef = useRef<HTMLInputElement>(null);
  const confirmRef = useRef<HTMLInputElement>(null);
  const { pending, run } = usePendingGuard();

  useEffect(() => {
    if (session.state === 'signed-in') navigate(ACCOUNT_PATHS.overview, { replace: true });
  }, [session, navigate]);

  const submit = (event: FormEvent) => {
    event.preventDefault();
    void run(async () => {
      const email = normalizedEmail(emailRef.current?.value ?? '');
      const password = passwordRef.current?.value ?? '';
      const confirm = confirmRef.current?.value ?? '';
      const problems = {
        email: emailProblem(email),
        password: newPasswordProblem(password),
        confirm: !confirm ? 'Enter the password again.' : confirm !== password ? 'The passwords don’t match.' : null,
      };
      setErrors(problems);
      setNotice(null);
      if (problems.email || problems.password || problems.confirm) {
        focusFirstInvalid([[problems.email, emailRef], [problems.password, passwordRef], [problems.confirm, confirmRef]]);
        return;
      }
      if (!await verifyContract()) return;
      const result = await api.register(email, password);
      if (result.ok) {
        for (const ref of [passwordRef, confirmRef]) if (ref.current) ref.current.value = '';
        memory.email = email;
        setCreated(true);
        focusDone();
        return;
      }
      if (result.status === 404) { setSession({ state: 'unavailable' }); return; }
      if (result.status === 409 && result.code === 'email_already_registered') {
        setErrors({ email: 'An account already uses this email address.' });
        setNotice({ tone: 'error', title: 'This email address already has an account',
          body: <>You can <Link href={ACCOUNT_PATHS.signIn} className="acct-link">sign in</Link> or <Link href={ACCOUNT_PATHS.recovery} className="acct-link">reset the password</Link>.</> });
      } else if (result.status === 422 && result.code === 'invalid_email') {
        setErrors({ email: 'Enter an email address like name@example.com.' });
        emailRef.current?.focus();
        return;
      } else if (result.status === 422 && (result.code === 'password_length' || result.code === 'invalid_password')) {
        setErrors({ password: 'Use 12–256 characters.' });
        passwordRef.current?.focus();
        return;
      } else {
        setNotice(UNREACHABLE);
      }
      focusNotice();
    });
  };

  let body: ReactNode;
  if (session.state === 'loading' || session.state === 'signed-in') body = <Pending label="Checking your account…" />;
  else if (session.state === 'unavailable') return <UnavailablePage note={NOTE_CREATE} />;
  else if (session.state === 'error') body = <Unreachable onRetry={() => void reload()} />;
  else if (created) body = (
    <div className="acct-state acct-state-success" ref={doneRef} tabIndex={-1} data-testid="account-created">
      <p className="acct-state-title acct-state-done">Your account is ready.</p>
      <p>Creating an account doesn’t sign you in. Sign in with the email and password you just chose.</p>
      <div className="acct-actions">
        <Link href={ACCOUNT_PATHS.signIn} className="acct-button acct-button-primary">Continue to sign in</Link>
      </div>
    </div>
  );
  else body = (
    <>
      {notice && <Notice notice={notice} focusRef={noticeRef} />}
      <form className="acct-form" onSubmit={submit} noValidate aria-labelledby="acct-title">
        <Field id="email" label="Email" kind="email" autoComplete="email" inputRef={emailRef} error={errors.email} />
        <Field id="new-password" label="Password" kind="password" autoComplete="new-password"
               inputRef={passwordRef} error={errors.password} hint="Use 12–256 characters." />
        <Field id="confirm-password" label="Confirm password" kind="password" autoComplete="new-password"
               inputRef={confirmRef} error={errors.confirm} />
        <div className="acct-actions acct-actions-form">
          <SubmitButton pending={pending} idle="Create account" busy="Creating account…" />
        </div>
      </form>
      <div className="acct-alternatives">
        <p>Already have an account? <Link href={ACCOUNT_PATHS.signIn} className="acct-link">Sign in</Link></p>
      </div>
    </>
  );

  return (
    <AccountLayout title="Create an account" note={NOTE_CREATE}
                   lede="Your account keeps your plan and account settings connected across devices.">
      {body}
    </AccountLayout>
  );
}

/* --- password recovery --------------------------------------------------------------------------- */

function RecoveryRequestPage() {
  const { session, reload, setSession } = useSession();
  const [sent, setSent] = useState(false);
  const [notice, setNotice] = useState<NoticeData | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [noticeRef, focusNotice] = useFocusOn<HTMLDivElement>();
  const [doneRef, focusDone] = useFocusOn<HTMLDivElement>();
  const emailRef = useRef<HTMLInputElement>(null);
  const { pending, run } = usePendingGuard();

  const submit = (event: FormEvent) => {
    event.preventDefault();
    void run(async () => {
      const email = normalizedEmail(emailRef.current?.value ?? '');
      const problem = emailProblem(email);
      setError(problem);
      setNotice(null);
      if (problem) { emailRef.current?.focus(); return; }
      const result = await api.requestRecovery(email);
      if (result.ok) { setSent(true); focusDone(); return; }
      if (result.status === 404) { setSession({ state: 'unavailable' }); return; }
      if (result.status === 422 && result.code === 'invalid_email') {
        setError('Enter an email address like name@example.com.');
        emailRef.current?.focus();
        return;
      }
      setNotice(result.status === 429
        ? { tone: 'error', title: 'Too many reset requests', body: waitPhrase(result.retryAfter) }
        : UNREACHABLE);
      focusNotice();
    });
  };

  let body: ReactNode;
  if (session.state === 'loading') body = <Pending label="Checking your account…" />;
  else if (session.state === 'unavailable') return <UnavailablePage note={NOTE_RECOVERY} />;
  else if (session.state === 'error') body = <Unreachable onRetry={() => void reload()} />;
  else if (sent) body = (
    <div className="acct-state acct-state-info" ref={doneRef} tabIndex={-1} data-testid="recovery-requested">
      <p className="acct-state-title">Check your email.</p>
      <p>If an account can be reset for that address, a reset link will arrive there shortly. It works once and expires after 30 minutes.</p>
      <p>Nothing arrived? Check spam, or request another link in a few minutes.</p>
      <div className="acct-actions">
        <button type="button" className="acct-button acct-button-secondary" onClick={() => setSent(false)}>Request another link</button>
        <Link href={ACCOUNT_PATHS.signIn} className="acct-link">Back to sign in</Link>
      </div>
    </div>
  );
  else body = (
    <>
      {notice && <Notice notice={notice} focusRef={noticeRef} />}
      <form className="acct-form" onSubmit={submit} noValidate aria-labelledby="acct-title">
        <Field id="email" label="Email" kind="email" autoComplete="email" inputRef={emailRef} error={error} />
        <div className="acct-actions acct-actions-form">
          <SubmitButton pending={pending} idle="Send reset link" busy="Sending…" />
          <Link href={ACCOUNT_PATHS.signIn} className="acct-link">Back to sign in</Link>
        </div>
      </form>
    </>
  );

  return (
    <AccountLayout title="Reset your password" note={NOTE_RECOVERY}
                   lede="Enter the email address on your account. We’ll send a link to choose a new password.">
      {body}
    </AccountLayout>
  );
}

function InvalidLink({ kind }: { kind: 'recovery' | 'verification' }) {
  return (
    <div className="acct-state acct-state-problem" data-testid="invalid-link">
      <p className="acct-state-title">This link is invalid or has expired.</p>
      {kind === 'recovery' ? (
        <>
          <p>Reset links work once and expire after 30 minutes. Request a new one to continue.</p>
          <div className="acct-actions"><Link href={ACCOUNT_PATHS.recovery} className="acct-button acct-button-primary">Request a new link</Link></div>
        </>
      ) : (
        <>
          <p>Verification links work once and expire after 24 hours. Sign in to request a new one from your account.</p>
          <div className="acct-actions"><Link href={ACCOUNT_PATHS.overview} className="acct-button acct-button-primary">Go to your account</Link></div>
        </>
      )}
    </div>
  );
}

type RecoveryStage = 'form' | 'done' | 'invalid' | 'unavailable';

function RecoveryConfirmPage() {
  // Only proves the feature is available; a reset never depends on a session.
  const { session, reload } = useSession();
  const [notice, setNotice] = useState<NoticeData | null>(null);
  const [errors, setErrors] = useState<{ password?: string | null; confirm?: string | null }>({});
  const [noticeRef, focusNotice] = useFocusOn<HTMLDivElement>();
  const [stateRef, focusState] = useFocusOn<HTMLDivElement>();
  const passwordRef = useRef<HTMLInputElement>(null);
  const confirmRef = useRef<HTMLInputElement>(null);
  const { pending, run } = usePendingGuard();

  const { initial, credential, isCurrent } = useCredential(useCallback((next: Credential) => {
    for (const ref of [passwordRef, confirmRef]) if (ref.current) ref.current.value = '';
    setErrors({});
    setNotice(null);
    setStage(next.token ? 'form' : 'invalid');
  }, []));
  const [stage, setStage] = useState<RecoveryStage>(initial ? 'form' : 'invalid');

  const submit = (event: FormEvent) => {
    event.preventDefault();
    void run(async () => {
      const password = passwordRef.current?.value ?? '';
      const confirm = confirmRef.current?.value ?? '';
      const problems = {
        password: newPasswordProblem(password),
        confirm: !confirm ? 'Enter the password again.' : confirm !== password ? 'The passwords don’t match.' : null,
      };
      setErrors(problems);
      setNotice(null);
      if (problems.password || problems.confirm) {
        focusFirstInvalid([[problems.password, passwordRef], [problems.confirm, confirmRef]]);
        return;
      }
      const taken = credential.current;
      if (!taken.token) { setStage('invalid'); focusState(); return; }
      const result = await api.confirmRecovery(taken.token, password);
      // A newer link arrived while this request was in flight: its form,
      // fields and credential are not this response's to change.
      if (!isCurrent(taken)) return;
      if (result.ok || (result.status === 400 && result.code === 'invalid_or_expired_token')) {
        credential.current = { token: null, generation: taken.generation };
        for (const ref of [passwordRef, confirmRef]) if (ref.current) ref.current.value = '';
        setStage(result.ok ? 'done' : 'invalid');
        focusState();
        return;
      }
      if (result.status === 404) {
        credential.current = { token: null, generation: taken.generation };
        setStage('unavailable');
        return;
      }
      if (result.status === 422) {
        setErrors({ password: 'Use 12–256 characters.' });
        passwordRef.current?.focus();
        return;
      }
      setNotice(result.status === 429
        ? { tone: 'error', title: 'Too many attempts', body: waitPhrase(result.retryAfter) }
        : { tone: 'error', title: 'Your password wasn’t changed', body: 'Kalillac couldn’t complete the reset. Try again.' });
      focusNotice();
    });
  };

  let body: ReactNode;
  if (session.state === 'loading') body = <Pending label="Checking your link…" />;
  else if (session.state === 'unavailable' || stage === 'unavailable') {
    return <UnavailablePage feature={session.state === 'unavailable' ? 'accounts' : 'recovery'} note={NOTE_RECOVERY} />;
  }
  else if (session.state === 'error') body = <Unreachable onRetry={() => void reload()} />;
  else if (stage === 'invalid') body = <div ref={stateRef} tabIndex={-1}><InvalidLink kind="recovery" /></div>;
  else if (stage === 'done') body = (
    <div className="acct-state acct-state-success" ref={stateRef} tabIndex={-1} data-testid="recovery-complete">
      <p className="acct-state-title acct-state-done">Your password has been changed.</p>
      <p>Every device that was signed in to this account has been signed out. You haven’t been signed in here, so sign in with your new password to continue.</p>
      <div className="acct-actions">
        <Link href={ACCOUNT_PATHS.signIn} className="acct-button acct-button-primary">Sign in</Link>
      </div>
    </div>
  );
  else body = (
    <>
      {notice && <Notice notice={notice} focusRef={noticeRef} />}
      <form className="acct-form" onSubmit={submit} noValidate aria-labelledby="acct-title">
        {/* Browsers expect a username field in a password form and otherwise log
            a diagnostic stamped with the page address, which can briefly still
            hold a credential. This one is empty, hidden from people and
            assistive technology, never read and never sent. */}
        <input type="text" name="username" autoComplete="username" hidden readOnly tabIndex={-1}
               aria-hidden="true" data-testid="recovery-username-field" />
        <Field id="new-password" label="New password" kind="password" autoComplete="new-password"
               inputRef={passwordRef} error={errors.password} hint="Use 12–256 characters." />
        <Field id="confirm-password" label="Confirm new password" kind="password" autoComplete="new-password"
               inputRef={confirmRef} error={errors.confirm} />
        <div className="acct-actions acct-actions-form">
          <SubmitButton pending={pending} idle="Change password" busy="Changing password…" />
        </div>
      </form>
    </>
  );

  return (
    <AccountLayout title="Choose a new password" note={NOTE_RECOVERY_CONFIRM}
                   lede="Changing your password signs out every device that is signed in to this account.">
      {body}
    </AccountLayout>
  );
}

/* --- email verification ---------------------------------------------------------------------------------- */

type VerifyStage = 'confirming' | 'done' | 'invalid' | 'retry' | 'unavailable';

function VerifyEmailPage() {
  const { session, reload } = useSession();
  const [retryNotice, setRetryNotice] = useState<NoticeData | null>(null);
  const [stateRef, focusState] = useFocusOn<HTMLDivElement>();
  // The generation whose automatic confirmation has started.
  const started = useRef(0);
  // Changes with each later credential so the confirmation effect runs again.
  const [arrival, setArrival] = useState(1);

  const { initial, credential, isCurrent } = useCredential(useCallback((next: Credential) => {
    setRetryNotice(null);
    setStage(next.token ? 'confirming' : 'invalid');
    setArrival(next.generation);
  }, []));
  const [stage, setStage] = useState<VerifyStage>(initial ? 'confirming' : 'invalid');

  const confirm = useCallback(async () => {
    const taken = credential.current;
    if (!taken.token) { setStage('invalid'); return; }
    setStage('confirming');
    const result = await api.confirmVerification(taken.token);
    // Only the credential this page is still working with may change it.
    if (!isCurrent(taken)) return;
    if (result.ok || (result.status === 400 && result.code === 'invalid_or_expired_token')) {
      credential.current = { token: null, generation: taken.generation };
      setStage(result.ok ? 'done' : 'invalid');
    } else if (result.status === 404) {
      credential.current = { token: null, generation: taken.generation };
      setStage('unavailable');
    } else {
      setRetryNotice(result.status === 429
        ? { tone: 'error', title: 'Too many attempts', body: waitPhrase(result.retryAfter) }
        : { tone: 'error', title: 'Your email wasn’t verified yet', body: 'Kalillac couldn’t complete the check. Try again.' });
      setStage('retry');
    }
    focusState();
  }, [credential, isCurrent, focusState]);

  useEffect(() => {
    const ready = session.state === 'signed-in' || session.state === 'signed-out';
    const current = credential.current.generation;
    if (ready && stage === 'confirming' && started.current !== current) {
      started.current = current;
      void confirm();
    }
  }, [session, stage, confirm, arrival, credential]);

  let body: ReactNode;
  if (session.state === 'loading') body = <Pending label="Checking your link…" />;
  else if (session.state === 'unavailable') return <UnavailablePage note={NOTE_VERIFY} />;
  else if (stage === 'unavailable') return <UnavailablePage feature="verification" note={NOTE_VERIFY} />;
  else if (session.state === 'error') body = <Unreachable onRetry={() => void reload()} />;
  else if (stage === 'invalid') body = <div ref={stateRef} tabIndex={-1}><InvalidLink kind="verification" /></div>;
  else if (stage === 'confirming') body = <Pending label="Confirming your email address…" />;
  else if (stage === 'done') body = (
    <div className="acct-state acct-state-success" ref={stateRef} tabIndex={-1} data-testid="verification-complete">
      <p className="acct-state-title acct-state-done">Your email address is verified.</p>
      <p>This doesn’t sign you in or change your password.</p>
      <div className="acct-actions">
        <Link href={ACCOUNT_PATHS.overview} className="acct-button acct-button-secondary">Go to your account</Link>
      </div>
    </div>
  );
  else body = (
    <div ref={stateRef} tabIndex={-1}>
      {retryNotice && <Notice notice={retryNotice} />}
      <div className="acct-actions">
        <button type="button" className="acct-button acct-button-primary" onClick={() => void confirm()}>Try again</button>
      </div>
    </div>
  );

  return (
    <AccountLayout title="Verify your email" note={NOTE_VERIFY}>
      {body}
    </AccountLayout>
  );
}

/* --- account overview -------------------------------------------------------------------------------------- */

type Loadable<T> = { state: 'loading' } | { state: 'ready'; value: T } | { state: 'unavailable' } | { state: 'error' };

/* Stripe sends the customer back to the overview: Checkout's success and cancel URLs carry
   ?checkout=success or ?checkout=cancelled, the portal returns with no query (all three are server
   configuration). The value only chooses which fixed notice to show; nothing is trusted from it, and
   access always follows the plan the server reports. */
type CheckoutReturn = 'success' | 'cancelled' | null;

// Exactly the two configured queries and nothing else: the site parses no query (a source guard keeps
// it that way), so anything added to the address simply shows no notice.
function checkoutReturnFrom(search: string): CheckoutReturn {
  if (search === '?checkout=success') return 'success';
  if (search === '?checkout=cancelled') return 'cancelled';
  return null;
}

function checkoutReturnNotice(returned: CheckoutReturn, tier: api.Entitlements['tier']): NoticeData | null {
  if (returned === 'success') {
    return tier === 'paid'
      ? { tone: 'success', title: 'Your paid plan is active', body: 'Stripe has confirmed your payment.' }
      : { tone: 'info', title: 'Your payment is being confirmed',
          body: 'Paid access appears here once Stripe confirms the payment, usually within a few minutes.' };
  }
  if (returned === 'cancelled' && tier === 'free') {
    return { tone: 'info', title: 'Checkout was cancelled',
      body: 'You left Stripe’s checkout before paying, so your plan hasn’t changed.' };
  }
  return null;
}

function AccountOverviewPage() {
  const [, navigate] = useLocation();
  const { session, context, reload, setSession } = useSession();
  // A saved display name replaces the one shown, for this same signed-in answer only.
  const nameSaved = useCallback((name: string) => {
    setSession(shown => shown.state === 'signed-in' ? { ...shown, user: { ...shown.user, display_name: name } } : shown);
  }, [setSession]);
  // Read once, without side effects; the query is then removed so a reload or a shared address
  // does not repeat the notice.
  const [checkoutReturn] = useState(() => checkoutReturnFrom(window.location.search));
  // From the chat: the Space and conversation to return to, and whether Billing was asked for.
  const [showBilling] = useState(() => takeArrival(window.location.search).billing);
  useEffect(() => {
    // Through the router (same path, so the page stays mounted); the only raw history change on these
    // pages remains the token-fragment scrub.
    if (window.location.search) navigate(ACCOUNT_PATHS.overview, { replace: true });
  }, [navigate]);
  const [plan, setPlan] = useState<Loadable<api.Entitlements>>({ state: 'loading' });
  const [billing, setBilling] = useState<Loadable<api.BillingStatus>>({ state: 'loading' });
  const [security, setSecurity] = useState<Loadable<api.AccountSecurity>>({ state: 'loading' });

  const sessionEnded = useCallback(() => {
    markSignedOut();
    carryNotice(SESSION_ENDED);
    navigate(signInFor(ACCOUNT_PATHS.overview), { replace: true });
  }, [navigate]);

  /* Phase 4C.2 account-request ownership: every read below is made for the account of the current account context
     and answered by the server for that account only (accountCall). An answer from a superseded context changes
     nothing, not even into an error: the context that superseded it reads again, or the page is replaced. */
  const loadPlan = useCallback(async () => {
    setPlan({ state: 'loading' });
    const result = await accountCall((account) => api.getEntitlements(undefined, account));
    if (!result) return;
    if (result.ok) setPlan({ state: 'ready', value: result.data });
    else if (result.status === 401) sessionEnded();
    else setPlan({ state: 'error' });
  }, [sessionEnded]);

  const loadBilling = useCallback(async () => {
    setBilling({ state: 'loading' });
    const result = await accountCall((account) => api.getBilling(account));
    if (!result) return;
    if (result.ok) setBilling({ state: 'ready', value: result.data });
    else if (result.status === 404) setBilling({ state: 'unavailable' });
    else if (result.status === 401) sessionEnded();
    else setBilling({ state: 'error' });
  }, [sessionEnded]);

  // Offered only where the server provides them; anything but a clear answer shows none.
  const loadSecurity = useCallback(async () => {
    setSecurity({ state: 'loading' });
    const result = await accountCall((account) => api.getAccountSecurity(account));
    if (!result) return;
    if (result.ok) setSecurity({ state: 'ready', value: result.data });
    else if (result.status === 401) sessionEnded();
    else setSecurity({ state: 'unavailable' });
  }, [sessionEnded]);

  useEffect(() => {
    // Not (or no longer) a confirmed signed-in session: what was loaded for one is forgotten, never shown again.
    if (session.state !== 'signed-in') {
      setPlan({ state: 'loading' });
      setBilling({ state: 'loading' });
      setSecurity({ state: 'loading' });
    }
    if (session.state === 'signed-out') {
      navigate(signInFor(ACCOUNT_PATHS.overview + (showBilling ? '?show=billing' : '')), { replace: true });
    }
    // Each account context (a session answer, or the same account confirmed again) reads its own sections.
    if (session.state === 'signed-in') { void loadPlan(); void loadBilling(); void loadSecurity(); }
  }, [session.state, context, navigate, loadPlan, loadBilling, loadSecurity, showBilling]);

  let body: ReactNode;
  let lede: ReactNode;
  const dashboard = session.state === 'signed-in';
  if (session.state === 'loading' || session.state === 'signed-out') body = <Pending label="Loading your account…" />;
  else if (session.state === 'unavailable') return <UnavailablePage note={NOTE_OVERVIEW} />;
  else if (session.state === 'error') body = <Unreachable onRetry={() => void reload()} />;
  else {
    lede = 'Your plan, files and security settings, in one place.';
    body = <Overview user={session.user} context={context} plan={plan} billing={billing}
                     security={security.state === 'ready' ? security.value : null}
                     onRetryPlan={() => void loadPlan()}
                     onRetryBilling={() => void loadBilling()} onSessionEnded={sessionEnded}
                     checkoutReturn={checkoutReturn} showBilling={showBilling}
                     onRefreshPlan={() => { void loadPlan(); void loadBilling(); }} onNameSaved={nameSaved} />;
  }

  return (
    <AccountLayout title="Your account" lede={lede} note={NOTE_OVERVIEW} wide={dashboard}>
      {body}
    </AccountLayout>
  );
}

/* The account's sections. Every panel stays mounted (hidden when it is not the selected one), so a section's
   state -- a typed password, the loaded file list, a notice -- survives a change of tab and nothing is asked of
   the server twice. The tabs follow the WAI-ARIA tabs pattern: one tab stop, arrow keys (either axis, since the
   list is a column on wide screens and a row on phones), Home and End. */
type TabId = 'overview' | 'subscription' | 'files' | 'security';

const TAB_ICON_PROPS = {
  viewBox: '0 0 24 24', fill: 'none', stroke: 'currentColor', strokeWidth: 1.9, strokeLinecap: 'round' as const,
  strokeLinejoin: 'round' as const, 'aria-hidden': true, focusable: false,
};

const TABS: Record<TabId, { label: string; icon: ReactNode }> = {
  overview: { label: 'Overview', icon: <svg {...TAB_ICON_PROPS}><rect x="3.5" y="3.5" width="7" height="7" rx="1.5"/><rect x="13.5" y="3.5" width="7" height="7" rx="1.5"/><rect x="3.5" y="13.5" width="7" height="7" rx="1.5"/><rect x="13.5" y="13.5" width="7" height="7" rx="1.5"/></svg> },
  subscription: { label: 'Subscription', icon: <svg {...TAB_ICON_PROPS}><rect x="3" y="5.5" width="18" height="13" rx="2.5"/><path d="M3 10h18"/><path d="M7 14.5h3"/></svg> },
  files: { label: 'My Files', icon: <svg {...TAB_ICON_PROPS}><path d="M4 7.5A2.5 2.5 0 0 1 6.5 5H10l2 2.5h5.5A2.5 2.5 0 0 1 20 10v6.5a2.5 2.5 0 0 1-2.5 2.5h-11A2.5 2.5 0 0 1 4 16.5z"/></svg> },
  security: { label: 'Security', icon: <svg {...TAB_ICON_PROPS}><path d="M12 3.5l7 2.6v5.2c0 4.3-2.9 7.6-7 9.2-4.1-1.6-7-4.9-7-9.2V6.1z"/><path d="m9.3 12.2 1.9 1.9 3.6-3.9"/></svg> },
};

function useAccountFiles(onSessionEnded: () => void, context: number) {
  const [files, setFiles] = useState<Loadable<api.StoredFile[]>>({ state: 'loading' });
  // The latest callback, without making the load depend on its identity: the list is asked for once when
  // the dashboard opens, and again only when the customer presses Try again.
  const ended = useRef(onSessionEnded);
  ended.current = onSessionEnded;
  const load = useCallback(async () => {
    setFiles({ state: 'loading' });
    const result = await accountCall((account) => api.listFiles(account));   // See the overview's reads.
    if (!result) return;
    if (result.ok) setFiles({ state: 'ready', value: result.data });
    else if (result.status === 401) ended.current();
    else setFiles({ state: 'error' });
  }, []);
  useEffect(() => { if (FILES_OFFERED) void load(); }, [load, context]);
  return { files, setFiles, load };
}

function Overview({ user, context, plan, billing, security, onRetryPlan, onRetryBilling, onSessionEnded, checkoutReturn,
                   showBilling = false, onRefreshPlan, onNameSaved }: {
  user: api.AccountUser; context: number; plan: Loadable<api.Entitlements>; billing: Loadable<api.BillingStatus>;
  security: api.AccountSecurity | null;
  onRetryPlan: () => void; onRetryBilling: () => void; onSessionEnded: () => void;
  checkoutReturn: CheckoutReturn; showBilling?: boolean; onRefreshPlan: () => void;
  onNameSaved: (name: string) => void;
}) {
  const [editingProfile, setEditingProfile] = useState(false);
  const profileButton = useRef<HTMLButtonElement>(null);
  const [profileNotice, setProfileNotice] = useState<NoticeData | null>(null);
  const [profileNoticeRef, focusProfileNotice] = useFocusOn<HTMLDivElement>();
  const closeProfile = () => setEditingProfile(false);
  // Once the dialog has closed (the page behind a modal dialog cannot take focus), focus returns to Update your
  // profile, unless a save just put its notice there to read.
  const profileWasOpen = useRef(false);
  useEffect(() => {
    if (editingProfile) { profileWasOpen.current = true; return; }
    if (!profileWasOpen.current) return;
    profileWasOpen.current = false;
    if (!profileNotice) profileButton.current?.focus();
  }, [editingProfile, profileNotice]);
  const profileSaved = (name: string) => {
    onNameSaved(name);
    setEditingProfile(false);
    setProfileNotice({ tone: 'success', title: 'Profile updated',
      body: <>Kalillac will greet you as <bdi>{name}</bdi>.</> });
    focusProfileNotice();
  };
  const [, navigate] = useLocation();
  const { returnTarget } = useCustomerSession();
  const tabs: TabId[] = FILES_OFFERED ? ['overview', 'subscription', 'files', 'security'] : ['overview', 'subscription', 'security'];
  // Asked for Billing (the Premium page's Upgrade, or the chat's Billing), or just back from Stripe: Subscription.
  const [tab, setTab] = useState<TabId>(showBilling || checkoutReturn ? 'subscription' : 'overview');
  const tabButtons = useRef<Partial<Record<TabId, HTMLButtonElement | null>>>({});
  const stored = useAccountFiles(onSessionEnded, context);
  const memberSince = formatDate(user.created_at, false);
  const [verification, setVerification] = useState<NoticeData | null>(null);
  const [verificationRef, focusVerification] = useFocusOn<HTMLDivElement>();
  const [signOutNotice, setSignOutNotice] = useState<NoticeData | null>(null);
  const [signOutRef, focusSignOut] = useFocusOn<HTMLDivElement>();
  const verify = usePendingGuard();
  const signOut = usePendingGuard();
  const tier = plan.state === 'ready' ? plan.value.tier : null;

  const select = (next: TabId, focus = false) => {
    setTab(next);
    if (focus) tabButtons.current[next]?.focus();
  };
  const onTabKey = (event: KeyboardEvent<HTMLButtonElement>) => {
    const index = tabs.indexOf(tab);
    let next: TabId | null = null;
    if (event.key === 'ArrowRight' || event.key === 'ArrowDown') next = tabs[(index + 1) % tabs.length];
    else if (event.key === 'ArrowLeft' || event.key === 'ArrowUp') next = tabs[(index + tabs.length - 1) % tabs.length];
    else if (event.key === 'Home') next = tabs[0];
    else if (event.key === 'End') next = tabs[tabs.length - 1];
    if (!next) return;
    event.preventDefault();
    select(next, true);
  };

  const requestVerification = () => void verify.run(async () => {
    const result = await accountCall((account) => api.requestVerification(account));
    if (!result) return;
    if (result.ok) {
      setVerification({ tone: 'success', title: 'Verification email requested',
        body: 'If it can be delivered, a link will arrive at your account address shortly. It expires after 24 hours.' });
    } else if (result.status === 401) { onSessionEnded(); return; }
    else if (result.status === 429) setVerification({ tone: 'error', title: 'Too many requests', body: waitPhrase(result.retryAfter) });
    else if (result.status === 404) setVerification({ tone: 'info', title: 'Email verification isn’t available right now' });
    else setVerification(UNREACHABLE);
    focusVerification();
  });

  const doSignOut = () => void signOut.run(async () => {
    const result = await accountCall((account) => api.logout(account));
    if (!result) return;
    if (result.ok) {
      markSignedOut();
      carryNotice(SIGNED_OUT);
      navigate(ACCOUNT_PATHS.signIn);
      return;
    }
    setSignOutNotice(UNREACHABLE);
    focusSignOut();
  });

  const periodEnd = billing.state === 'ready' ? formatDate(billing.value.current_period_end, true) : null;
  const fileCount = stored.files.state === 'ready' ? stored.files.value.length : null;
  const fileBytes = stored.files.state === 'ready' ? stored.files.value.reduce((sum, file) => sum + file.size, 0) : 0;
  const securityItems = ['Sign out', security?.sessions ? 'signed-in sessions' : null,
    security?.password_change ? 'password' : null, security?.deletion_request ? 'account deletion' : null]
    .filter((item): item is string => item !== null);
  const panel = (id: TabId) => ({
    role: 'tabpanel' as const, id: `acct-panel-${id}`, 'aria-labelledby': `acct-tab-${id}`, hidden: tab !== id,
    className: 'dash-panel', 'data-testid': `account-panel-${id}`,
  });

  return (
    <div className="dash" data-testid="account-dashboard">
      <div className="dash-tabs" role="tablist" aria-label="Account sections">
        {tabs.map((id) => (
          <button key={id} type="button" role="tab" id={`acct-tab-${id}`} className="dash-tab"
                  aria-selected={tab === id} aria-controls={`acct-panel-${id}`} tabIndex={tab === id ? 0 : -1}
                  ref={(element) => { tabButtons.current[id] = element; }}
                  onClick={() => select(id)} onKeyDown={onTabKey} data-testid={`account-tab-${id}`}>
            <span className="dash-tab-icon">{TABS[id].icon}</span>{TABS[id].label}
          </button>
        ))}
      </div>

      <div className="dash-panels">
        <div {...panel('overview')}>
          <div className="acct-overview">
            {returnTarget && (
              <a className="acct-return" href={chatHref(returnTarget)} data-testid="link-return-to-space">
                <span aria-hidden="true">←</span>
                {returnTarget.conversation ? 'Back to your Space and conversation' : 'Back to your Space'}
              </a>
            )}
            <section className="acct-identity" aria-labelledby="acct-details-heading" data-tier={tier ?? undefined}>
              <h2 id="acct-details-heading" className="sr-only">Account details</h2>
              <div className="acct-identity-main">
                <p className="acct-greeting" data-testid="account-greeting">
                  {user.display_name
                    ? <>Hey there, <bdi data-testid="account-display-name">{user.display_name}</bdi>!</>
                    : 'Hey there!'}
                </p>
                <p className="acct-identity-email" data-testid="account-email">{user.email}</p>
                {memberSince && <p className="acct-identity-meta">Member since <span data-testid="account-member-since">{memberSince}</span></p>}
                <button type="button" ref={profileButton} className="acct-button acct-button-secondary acct-button-compact acct-profile-button"
                        aria-haspopup="dialog" onClick={() => { if (accountCheckPending()) return; setProfileNotice(null); setEditingProfile(true); }}
                        data-testid="button-update-profile">Update your profile</button>
              </div>
              <p className="acct-plan" data-testid="account-plan">
                {plan.state === 'ready' ? (plan.value.tier === 'paid'
                    ? <><svg className="acct-premium-mark" viewBox="0 0 24 24" aria-hidden="true" focusable="false"><path d="M12 2.5l2.6 6.2 6.4.5-4.9 4.2 1.5 6.3L12 16.4l-5.6 3.3 1.5-6.3L3 9.2l6.4-.5z" fill="currentColor"/></svg><span>Kalillac Premium</span></> : 'Free account')
                  : plan.state === 'loading' ? <span className="acct-quiet-inline">Loading…</span>
                    : <span className="acct-inline-problem">Couldn’t load your plan. <button type="button" className="acct-text-button" onClick={onRetryPlan}>Try again</button></span>}
              </p>
            </section>
            {profileNotice && <Notice notice={profileNotice} focusRef={profileNoticeRef} />}
            <ProfileDialog open={editingProfile} current={user.display_name} onClose={closeProfile} opener={profileButton}
                           onSaved={profileSaved} onSessionEnded={onSessionEnded} />

            {user.email_verified !== undefined && (
              <section className="acct-section acct-section-row" aria-labelledby="acct-verification-heading">
                <div className="acct-section-head">
                  <h2 id="acct-verification-heading" className="acct-section-title">Email verification</h2>
                  <div className="acct-section-value" data-testid="account-verification">
                    {user.email_verified ? <span className="acct-verified">Verified</span> : (
                      <div className="acct-row-detail">
                        <span className="acct-unverified">Not verified yet</span>
                        <button type="button" className="acct-button acct-button-secondary acct-button-compact"
                                aria-disabled={verify.pending || undefined} onClick={requestVerification}
                                data-testid="button-request-verification">
                          {verify.pending && <Spinner />}{verify.pending ? 'Requesting…' : 'Send verification email'}
                        </button>
                      </div>
                    )}
                  </div>
                </div>
                {verification && <Notice notice={verification} focusRef={verificationRef} />}
              </section>
            )}

            <ul className="dash-cards" aria-label="Your account at a glance">
              <li className="dash-card" data-testid="summary-subscription">
                <span className="dash-card-label"><span className="dash-card-icon dash-card-icon-plan"><svg {...PREMIUM_ICON_PROPS}><path d="M12 3l2.6 5.3 5.9.9-4.3 4.1 1 5.8-5.2-2.7-5.2 2.7 1-5.8-4.3-4.1 5.9-.9z"/></svg></span>Subscription</span>
                <span className="dash-card-value">{tier === 'paid' ? 'Kalillac Premium' : tier === 'free' ? 'Free' : '…'}</span>
                <span className="dash-card-meta">
                  {tier === 'paid' ? (periodEnd ? `Current billing period ends ${periodEnd}.` : 'Your plan and billing.')
                    : tier === 'free' ? 'Kalillac Premium adds more reasoning effort and real files.' : 'Your plan and billing.'}
                </span>
                <button type="button" className="dash-card-link" onClick={() => select('subscription', true)}
                        data-testid="summary-open-subscription">{tier === 'free' ? 'See plans and upgrade' : 'Manage subscription'}</button>
              </li>
              {FILES_OFFERED && (
                <li className="dash-card" data-testid="summary-files">
                  <span className="dash-card-label"><span className="dash-card-icon"><svg {...PREMIUM_ICON_PROPS}><path d="M3 7a2 2 0 0 1 2-2h4l2 2h8a2 2 0 0 1 2 2v8a2 2 0 0 1-2 2H5a2 2 0 0 1-2-2z"/></svg></span>My Files</span>
                  <span className="dash-card-value">
                    {fileCount === null ? '…' : fileCount === 0 ? 'No files' : `${fileCount} ${fileCount === 1 ? 'file' : 'files'}`}
                  </span>
                  <span className="dash-card-meta">
                    {fileCount ? `${fileSize(fileBytes)} stored. Each file stays available for 30 days.`
                      : 'Files you attach and documents Kalillac creates are kept here.'}
                  </span>
                  <button type="button" className="dash-card-link" onClick={() => select('files', true)}
                          data-testid="summary-open-files">Open My Files</button>
                </li>
              )}
              <li className="dash-card" data-testid="summary-security">
                <span className="dash-card-label"><span className="dash-card-icon"><svg {...PREMIUM_ICON_PROPS}><path d="M12 3l8 3v6c0 4.5-3.4 8.3-8 9-4.6-.7-8-4.5-8-9V6z"/><path d="m9 12 2 2 4-4"/></svg></span>Security</span>
                <span className="dash-card-value">Your sign-in</span>
                <span className="dash-card-meta">{securityItems.length > 1
                  ? `${securityItems.slice(0, -1).join(', ')} and ${securityItems[securityItems.length - 1]}.` : 'Sign out of this browser.'}</span>
                <button type="button" className="dash-card-link" onClick={() => select('security', true)}
                        data-testid="summary-open-security">Open Security</button>
              </li>
            </ul>

            <section className="dash-appearance" aria-labelledby="acct-appearance-heading" data-testid="appearance-section">
              <div className="dash-appearance-head">
                <h2 id="acct-appearance-heading" className="acct-section-title">Appearance</h2>
                <p className="acct-section-text">Choose how Kalillac looks in this browser. The choice is kept in this browser only.</p>
              </div>
              <AppearanceControl variant="cards" labelledBy="acct-appearance-heading" />
            </section>

            {tier === 'free' && billing.state === 'ready' && <PremiumDiscovery context={context} />}
          </div>
        </div>

        <div {...panel('subscription')}>
          {billing.state === 'loading' && <Pending label="Loading your plan and billing…" />}
          {billing.state === 'error' && (
            <section className="acct-section" aria-labelledby="acct-billing-heading">
              <h2 id="acct-billing-heading" className="acct-section-title">Plan and billing</h2>
              <p className="acct-inline-problem">Billing details couldn’t be loaded. <button type="button" className="acct-text-button" onClick={onRetryBilling}>Try again</button></p>
            </section>
          )}
          {billing.state === 'unavailable' && (
            <section className="acct-section" aria-labelledby="acct-plan-heading" data-testid="plan-section">
              <h2 id="acct-plan-heading" className="acct-section-title">Your plan</h2>
              <p className="acct-section-text">
                {tier === 'paid' ? 'This account has Kalillac Premium.' : tier === 'free' ? 'This account is on the Free plan.' : 'Your plan couldn’t be loaded.'}
                {' '}Billing isn’t available here right now.
              </p>
            </section>
          )}
          {billing.state === 'ready' && plan.state === 'ready' && (
            <BillingSection status={billing.value} tier={plan.value.tier} emailVerified={user.email_verified}
                            onSessionEnded={onSessionEnded} checkoutReturn={checkoutReturn} onRefreshPlan={onRefreshPlan} />
          )}
          {billing.state === 'ready' && plan.state !== 'ready' && (
            <p className="acct-inline-problem">Your plan couldn’t be loaded. <button type="button" className="acct-text-button" onClick={onRetryPlan}>Try again</button></p>
          )}
        </div>

        {FILES_OFFERED && (
          <div {...panel('files')}>
            <FilesSection files={stored.files} setFiles={stored.setFiles} load={stored.load} onSessionEnded={onSessionEnded} />
          </div>
        )}

        <div {...panel('security')}>
          <section className="acct-section acct-setting" aria-labelledby="acct-session-heading">
            <div className="acct-setting-head">
              <h2 id="acct-session-heading" className="acct-section-title">This browser</h2>
              <p className="acct-section-text">Signing out ends this browser’s account session. Temporary chat isn’t affected.</p>
            </div>
            <div className="acct-setting-body">
              {signOutNotice && <Notice notice={signOutNotice} focusRef={signOutRef} />}
              <div className="acct-actions">
                <button type="button" className="acct-button acct-button-secondary" aria-disabled={signOut.pending || undefined}
                        onClick={doSignOut} data-testid="button-sign-out">
                  {signOut.pending && <Spinner />}{signOut.pending ? 'Signing out…' : 'Sign out'}
                </button>
              </div>
            </div>
          </section>
          {security?.sessions && <SessionsSection onSessionEnded={onSessionEnded} />}
          {security?.password_change && <PasswordSection onSessionEnded={onSessionEnded} />}
          {security?.deletion_request && <DeletionSection paid={tier === 'paid'} onSessionEnded={onSessionEnded} />}
        </div>

        <aside className="dash-note" aria-labelledby="acct-note-heading">
          <h2 id="acct-note-heading">{NOTE_OVERVIEW.title}</h2>
          <p>{NOTE_OVERVIEW.body}</p>
        </aside>
      </div>
    </div>
  );
}

/* --- Kalillac Premium, for a Free account ------------------------------------------------------------------------
   What Premium adds here, as practical benefits, and nothing this deployment does not offer (account-api
   getPremiumCapabilities). No amount is stated (this page is not told one) and there is no urgency: Explore
   Kalillac Premium opens the Premium page (/account/premium), which sets out the plans and leads to the upgrade
   in Plan and billing, where Stripe's checkout (which shows the cost before any payment) starts. */

type PremiumItem = { key: string; title: string; text: string; icon: ReactNode };

const PREMIUM_ICON_PROPS = {
  viewBox: '0 0 24 24', fill: 'none', stroke: 'currentColor', strokeWidth: 1.8, strokeLinecap: 'round' as const,
  strokeLinejoin: 'round' as const, 'aria-hidden': true, focusable: false,
};

function PremiumDiscovery({ context }: { context: number }) {
  const [capabilities, setCapabilities] = useState<api.PremiumCapabilities | null>(null);
  useEffect(() => {
    let alive = true;
    setCapabilities(null);
    const asked = accountContext();
    if (asked.account === null || accountCheckPending()) return;
    void api.getPremiumCapabilities(FILES_OFFERED, asked.account).then((found) => {
      if (alive && stillCurrent(asked)) setCapabilities(found);
    });
    return () => { alive = false; };
  }, [context]);
  if (!capabilities) return null;
  const items: PremiumItem[] = [];
  if (capabilities.deepReasoning) {
    items.push({ key: 'deep', title: 'Deep reasoning',
      text: 'Extra reasoning effort for demanding work: complex programming problems, mathematical reasoning and multi-step analysis. Choose Deep in the chat when a question calls for it.',
      icon: <svg {...PREMIUM_ICON_PROPS}><path d="M12 3l8 4-8 4-8-4z"/><path d="M4 12l8 4 8-4"/><path d="M4 17l8 4 8-4"/></svg> });
  }
  if (capabilities.files) {
    items.push({ key: 'files', title: 'Files',
      text: 'Attach supported documents to a message and ask Kalillac to summarize or work with them, and have it create Word, Excel, PowerPoint and PDF files you can download.',
      icon: <svg {...PREMIUM_ICON_PROPS}><path d="M14 3H7a2 2 0 0 0-2 2v14a2 2 0 0 0 2 2h10a2 2 0 0 0 2-2V8z"/><path d="M14 3v5h5"/><path d="M9 14h6"/><path d="M9 17h4"/></svg> });
  }
  if (!items.length) return null;
  return (
    <section className="acct-section acct-premium" aria-labelledby="acct-premium-heading" data-testid="premium-discovery">
      <h2 id="acct-premium-heading" className="acct-section-title acct-premium-title">
        <svg className="acct-premium-mark" viewBox="0 0 24 24" aria-hidden="true" focusable="false"><path d="M12 2.5l2.6 6.2 6.4.5-4.9 4.2 1.5 6.3L12 16.4l-5.6 3.3 1.5-6.3L3 9.2l6.4-.5z" fill="currentColor"/></svg><span>What Kalillac Premium adds</span>
      </h2>
      <ul className="acct-premium-list">
        {items.map((item) => (
          <li key={item.key} data-testid={`premium-${item.key}`}>
            <span className="acct-premium-icon">{item.icon}</span>
            <span><strong>{item.title}</strong><span className="acct-premium-text">{item.text}</span></span>
          </li>
        ))}
      </ul>
      <div className="acct-premium-more">
        <Link href={ACCOUNT_PATHS.premium} className="acct-button acct-button-secondary acct-button-compact"
              data-testid="button-explore-premium">
          Explore Kalillac Premium
          <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth={2} strokeLinecap="round"
               strokeLinejoin="round" aria-hidden="true" focusable="false"><path d="M5 12h14"/><path d="m13 6 6 6-6 6"/></svg>
        </Link>
      </div>
    </section>
  );
}

/* --- the account's stored files (a files deployment: data-kalillac-files="on") ----------------------------------
   Every file the account holds, expired ones included: a customer can download a file while it is available and
   delete any of them, whatever the plan (Codex F6). Nothing here uploads or makes a file. */

const FILES_OFFERED = document.documentElement.getAttribute('data-kalillac-files') === 'on';

function fileSize(bytes: number): string {
  if (bytes < 1024) return `${bytes} ${bytes === 1 ? 'byte' : 'bytes'}`;
  const kib = bytes / 1024;
  if (kib < 1024) return `${kib < 10 ? kib.toFixed(1) : Math.round(kib)} KB`;
  const mib = kib / 1024;
  return `${mib < 10 ? mib.toFixed(1) : Math.round(mib)} MB`;
}

/* What a stored file is, from its name: a short badge and a plain description. Presentation only. */
const FILE_KINDS: Record<string, { label: string; tone: string }> = {
  pdf: { label: 'PDF document', tone: 'pdf' },
  docx: { label: 'Word document', tone: 'doc' }, doc: { label: 'Word document', tone: 'doc' },
  xlsx: { label: 'Excel workbook', tone: 'sheet' }, xls: { label: 'Excel workbook', tone: 'sheet' },
  csv: { label: 'CSV data', tone: 'sheet' },
  pptx: { label: 'PowerPoint presentation', tone: 'slides' }, ppt: { label: 'PowerPoint presentation', tone: 'slides' },
  md: { label: 'Markdown document', tone: 'text' }, txt: { label: 'Text file', tone: 'text' },
  json: { label: 'JSON file', tone: 'text' },
  png: { label: 'Image', tone: 'image' }, jpg: { label: 'Image', tone: 'image' }, jpeg: { label: 'Image', tone: 'image' },
  webp: { label: 'Image', tone: 'image' }, gif: { label: 'Image', tone: 'image' },
};

function fileKind(filename: string): { badge: string; label: string; tone: string } {
  const dot = filename.lastIndexOf('.');
  const extension = dot > 0 ? filename.slice(dot + 1).toLowerCase() : '';
  const known = FILE_KINDS[extension];
  const badge = /^[a-z0-9]{1,4}$/.test(extension) ? extension.toUpperCase() : 'FILE';
  return { badge, label: known ? known.label : 'File', tone: known ? known.tone : 'other' };
}

function FilesSection({ files, setFiles, load, onSessionEnded }: {
  files: Loadable<api.StoredFile[]>;
  setFiles: (update: (current: Loadable<api.StoredFile[]>) => Loadable<api.StoredFile[]>) => void;
  load: () => Promise<void>; onSessionEnded: () => void;
}) {
  // The file whose deletion is being confirmed. Choosing Delete only opens the dialog; nothing is deleted
  // until Delete file is pressed there.
  const [target, setTarget] = useState<api.StoredFile | null>(null);
  const [open, setOpen] = useState(false);
  const [problem, setProblem] = useState<NoticeData | null>(null);
  const [notice, setNotice] = useState<NoticeData | null>(null);
  const [noticeRef, focusNotice] = useFocusOn<HTMLDivElement>();
  const remove = usePendingGuard();

  const ask = (file: api.StoredFile) => {
    if (accountCheckPending()) return;
    setNotice(null); setProblem(null); setTarget(file); setOpen(true);
  };
  const cancel = () => { setOpen(false); setProblem(null); };
  // The account is being confirmed: the confirmation is closed and the file it named is forgotten.
  const withdraw = () => { setOpen(false); setProblem(null); setTarget(null); };

  const deleteFile = (file: api.StoredFile) => void remove.run(async () => {
    setProblem(null);
    const result = await accountCall((account) => api.deleteFile(file.id, account));
    if (!result) return;
    if (result.ok || result.status === 404) {   // Gone either way: it is no longer in the account.
      setOpen(false);
      setFiles((current) => current.state === 'ready'
        ? { state: 'ready', value: current.value.filter((item) => item.id !== file.id) } : current);
      setNotice({ tone: 'success', title: 'File deleted', body: `${file.filename} was removed from your account.` });
      focusNotice();
    } else if (result.status === 401) { setOpen(false); onSessionEnded(); }
    else setProblem(result.status === 0 ? UNREACHABLE : SECURITY_UNAVAILABLE);
  });

  const count = files.state === 'ready' ? files.value.length : 0;
  const total = files.state === 'ready' ? files.value.reduce((sum, file) => sum + file.size, 0) : 0;

  return (
    <section className="acct-section acct-files-section" aria-labelledby="acct-files-heading" data-testid="files-section">
      <div className="acct-files-head">
        <div>
          <h2 id="acct-files-heading" className="acct-section-title">My Files</h2>
          <p className="acct-section-text">
            Files you attach and documents Kalillac creates are stored in your account and stay available for 30 days,
            even when the conversation was temporary. Download a file while it’s available, or delete it at any time.
          </p>
        </div>
        {count > 0 && (
          <p className="acct-files-summary" data-testid="files-summary">
            <strong>{count} {count === 1 ? 'file' : 'files'}</strong><span>{fileSize(total)} stored</span>
          </p>
        )}
      </div>
      {notice && <Notice notice={notice} focusRef={noticeRef} />}
      {files.state === 'loading' && <Pending label="Loading your files…" />}
      {files.state === 'error' && (
        <p className="acct-inline-problem">Your files couldn’t be loaded. <button type="button" className="acct-text-button"
          onClick={() => void load()}>Try again</button></p>
      )}
      {files.state === 'ready' && count === 0 && (
        <div className="acct-empty" data-testid="files-empty">
          <span className="acct-empty-mark" aria-hidden="true">{TABS.files.icon}</span>
          <p className="acct-empty-title">No files yet</p>
          <p className="acct-empty-text">Files you attach to a message and documents Kalillac creates for you appear here.</p>
        </div>
      )}
      {files.state === 'ready' && count > 0 && (
        <ul className="acct-files" data-testid="files-list">
          {files.value.map((file) => {
            const until = formatDate(file.expires_at, true);
            const download = file.available ? api.fileDownloadPath(file.id) : null;
            const kind = fileKind(file.filename);
            return (
              <li key={file.id} className="acct-file" data-testid="file-row" data-available={file.available}>
                <span className={`file-badge file-badge-${kind.tone}`} aria-hidden="true">{kind.badge}</span>
                <div className="acct-file-main">
                  <span className="acct-file-name" title={file.filename}>{file.filename}</span>
                  <span className="acct-file-meta">
                    <span>{kind.label}</span><span>{fileSize(file.size)}</span>
                    <span className={file.available ? undefined : 'acct-file-expired'}>
                      {file.available ? (until ? `Available until ${until}` : 'Available') : 'Expired, no longer downloadable'}
                    </span>
                  </span>
                </div>
                <div className="acct-file-actions">
                  {download && (
                    <a className="acct-button acct-button-secondary acct-button-compact" href={download}
                       download={file.filename} aria-label={`Download ${file.filename}`} data-testid="link-download-file">
                      <svg {...TAB_ICON_PROPS}><path d="M12 4v11"/><path d="m7 10.5 5 5 5-5"/><path d="M5 19.5h14"/></svg>Download
                    </a>
                  )}
                  <button type="button" className="acct-button acct-button-danger-quiet acct-button-compact"
                          onClick={() => ask(file)} aria-haspopup="dialog"
                          aria-label={`Delete ${file.filename}`} data-testid="button-delete-file">
                    <svg {...TAB_ICON_PROPS}><path d="M4 7h16"/><path d="M9 7V5a1 1 0 0 1 1-1h4a1 1 0 0 1 1 1v2"/><path d="M6 7l1 12a2 2 0 0 0 2 2h6a2 2 0 0 0 2-2l1-12"/></svg>Delete
                  </button>
                </div>
              </li>
            );
          })}
        </ul>
      )}
      <ConfirmDialog open={open} title="Permanently delete this file?" confirmLabel="Delete file" busyLabel="Deleting…"
                     pending={remove.pending} error={problem} testid="dialog-delete-file"
                     onConfirm={() => { if (target) deleteFile(target); }} onCancel={cancel} onWithdraw={withdraw}>
        <p className="k-dialog-file" data-testid="dialog-delete-file-name">{target?.filename}</p>
        <p>This removes the file from your account. It can’t be undone.</p>
      </ConfirmDialog>
    </section>
  );
}

/* --- account security: sessions, password, deletion request --------------------------------------------------- */

const SECURITY_UNAVAILABLE: NoticeData = {
  tone: 'error', title: 'That couldn’t be completed right now', body: 'Try again in a few minutes.',
};

/* Every failure these operations share. A wrong current password is handled by its own field. */
function securityProblem(result: api.ApiError): NoticeData {
  if (result.status === 0) return UNREACHABLE;
  if (result.status === 429) return { tone: 'error', title: 'Too many attempts', body: waitPhrase(result.retryAfter) };
  if (result.status === 403 && result.code === 'account_unavailable') {
    return { tone: 'error', title: 'This account can’t be changed right now' };
  }
  return SECURITY_UNAVAILABLE;
}

function SessionsSection({ onSessionEnded }: { onSessionEnded: () => void }) {
  const [, navigate] = useLocation();
  const [notice, setNotice] = useState<NoticeData | null>(null);
  const [noticeRef, focusNotice] = useFocusOn<HTMLDivElement>();
  const others = usePendingGuard();
  const everywhere = usePendingGuard();

  const signOutOthers = () => void others.run(async () => {
    setNotice(null);
    const result = await accountCall((account) => api.revokeOtherSessions(account));
    if (!result) return;
    if (result.ok) {
      setNotice({ tone: 'success', title: 'Other sessions were signed out', body: 'This browser stays signed in.' });
    } else if (result.status === 401) { onSessionEnded(); return; }
    else setNotice(securityProblem(result));
    focusNotice();
  });

  const signOutEverywhere = () => void everywhere.run(async () => {
    setNotice(null);
    const result = await accountCall((account) => api.revokeAllSessions(account));
    if (!result) return;
    if (result.ok) {
      carryNotice({ tone: 'info', title: 'You’re signed out everywhere', body: 'Sign in again to continue.' });
      navigate(ACCOUNT_PATHS.signIn);
      return;
    }
    if (result.status === 401) { onSessionEnded(); return; }
    setNotice(securityProblem(result));
    focusNotice();
  });

  return (
    <section className="acct-section acct-setting" aria-labelledby="acct-sessions-heading" data-testid="sessions-section">
      <div className="acct-setting-head">
        <h2 id="acct-sessions-heading" className="acct-section-title">Signed-in sessions</h2>
        <p className="acct-section-text">If you signed in on a device you no longer use, sign that session out here.</p>
      </div>
      <div className="acct-setting-body">
      {notice && <Notice notice={notice} focusRef={noticeRef} />}
      <div className="acct-actions">
        <button type="button" className="acct-button acct-button-secondary" aria-disabled={others.pending || undefined}
                onClick={signOutOthers} data-testid="button-revoke-others">
          {others.pending && <Spinner />}{others.pending ? 'Signing out…' : 'Sign out other sessions'}
        </button>
        <button type="button" className="acct-button acct-button-secondary" aria-disabled={everywhere.pending || undefined}
                onClick={signOutEverywhere} data-testid="button-revoke-all">
          {everywhere.pending && <Spinner />}{everywhere.pending ? 'Signing out…' : 'Sign out everywhere'}
        </button>
      </div>
      </div>
    </section>
  );
}

function PasswordSection({ onSessionEnded }: { onSessionEnded: () => void }) {
  const current = useRef<HTMLInputElement>(null);
  const next = useRef<HTMLInputElement>(null);
  const [currentError, setCurrentError] = useState<string | null>(null);
  const [nextError, setNextError] = useState<string | null>(null);
  const [notice, setNotice] = useState<NoticeData | null>(null);
  const [noticeRef, focusNotice] = useFocusOn<HTMLDivElement>();
  const guard = usePendingGuard();

  const submit = (event: FormEvent) => {
    event.preventDefault();
    void guard.run(async () => {
      const currentValue = current.current?.value ?? '';
      const nextValue = next.current?.value ?? '';
      const currentProblem = currentValue ? null : 'Enter your current password.';
      const nextProblem = newPasswordProblem(nextValue);
      setCurrentError(currentProblem);
      setNextError(nextProblem);
      setNotice(null);
      if (currentProblem || nextProblem) {
        focusFirstInvalid([[currentProblem, current], [nextProblem, next]]);
        return;
      }
      const result = await accountCall((account) => api.changePassword(currentValue, nextValue, account));
      if (!result) return;
      if (result.ok) {
        if (current.current) current.current.value = '';
        if (next.current) next.current.value = '';
        setNotice({ tone: 'success', title: 'Your password was changed',
          body: 'Every other session of this account was signed out. This browser stays signed in.' });
        focusNotice();
        return;
      }
      if (result.status === 401) { onSessionEnded(); return; }
      if (result.status === 403 && result.code === 'invalid_current_password') {
        setCurrentError('That isn’t your current password.');
        current.current?.focus();
        return;
      }
      if (result.status === 422 && result.code === 'password_length') {
        setNextError('Use 12–256 characters.');
        next.current?.focus();
        return;
      }
      setNotice(securityProblem(result));
      focusNotice();
    });
  };

  return (
    <section className="acct-section acct-setting" aria-labelledby="acct-password-heading" data-testid="password-section">
      <div className="acct-setting-head">
        <h2 id="acct-password-heading" className="acct-section-title">Password</h2>
        <p className="acct-section-text">Changing your password signs out every other session of this account.</p>
      </div>
      <div className="acct-setting-body">
      {notice && <Notice notice={notice} focusRef={noticeRef} />}
      <form className="acct-form acct-form-inline" onSubmit={submit} noValidate aria-labelledby="acct-password-heading">
        <Field id="security-current-password" label="Current password" kind="password" autoComplete="current-password"
               inputRef={current} error={currentError} />
        <Field id="security-new-password" label="New password" kind="password" autoComplete="new-password"
               inputRef={next} error={nextError} hint="12–256 characters" />
        <div className="acct-actions acct-actions-form">
          <SubmitButton pending={guard.pending} idle="Change password" busy="Changing…" />
        </div>
      </form>
      </div>
    </section>
  );
}

function DeletionSection({ paid, onSessionEnded }: { paid: boolean; onSessionEnded: () => void }) {
  const [, navigate] = useLocation();
  const [open, setOpen] = useState(false);
  const password = useRef<HTMLInputElement>(null);
  const [passwordError, setPasswordError] = useState<string | null>(null);
  const [notice, setNotice] = useState<NoticeData | null>(null);
  const [noticeRef, focusNotice] = useFocusOn<HTMLDivElement>();
  const guard = usePendingGuard();

  useEffect(() => {
    if (open) password.current?.focus();
  }, [open]);

  const submit = (event: FormEvent) => {
    event.preventDefault();
    void guard.run(async () => {
      const value = password.current?.value ?? '';
      const problem = value ? null : 'Enter your current password.';
      setPasswordError(problem);
      setNotice(null);
      if (problem) { password.current?.focus(); return; }
      const result = await accountCall((account) => api.requestAccountDeletion(value, account));
      if (!result) return;
      if (result.ok) {
        carryNotice({ tone: 'info', title: 'Your deletion request was received',
          body: 'This account is signed out everywhere and can no longer be used to sign in.' });
        navigate(ACCOUNT_PATHS.signIn);
        return;
      }
      if (result.status === 401) { onSessionEnded(); return; }
      if (result.status === 403 && result.code === 'invalid_current_password') {
        setPasswordError('That isn’t your current password.');
        password.current?.focus();
        return;
      }
      setNotice(securityProblem(result));
      focusNotice();
    });
  };

  return (
    <section className="acct-section acct-setting acct-setting-danger" aria-labelledby="acct-deletion-heading" data-testid="deletion-section">
      <div className="acct-setting-head">
        <h2 id="acct-deletion-heading" className="acct-section-title">Delete this account</h2>
        <p className="acct-section-text">
          Requesting deletion signs this account out everywhere and closes sign-in to it. It can’t be undone from this page.
        </p>
        {paid && (
          <p className="acct-section-text" data-testid="deletion-subscription-note">
            This request doesn’t cancel a paid subscription. Cancel it first in Manage billing.
          </p>
        )}
      </div>
      <div className="acct-setting-body">
      {notice && <Notice notice={notice} focusRef={noticeRef} />}
      {!open ? (
        <div className="acct-actions">
          <button type="button" className="acct-button acct-button-danger" onClick={() => setOpen(true)}
                  aria-expanded={false} data-testid="button-open-deletion">
            Request account deletion
          </button>
        </div>
      ) : (
        <form className="acct-form acct-form-inline" onSubmit={submit} noValidate aria-labelledby="acct-deletion-heading">
          <Field id="deletion-current-password" label="Current password, to confirm" kind="password"
                 autoComplete="current-password" inputRef={password} error={passwordError} />
          <div className="acct-actions acct-actions-form">
            <button type="submit" className="acct-button acct-button-danger" aria-disabled={guard.pending || undefined}
                    data-pending={guard.pending || undefined} data-testid="button-request-deletion">
              {guard.pending && <Spinner />}{guard.pending ? 'Requesting…' : 'Request deletion of this account'}
            </button>
            <button type="button" className="acct-text-button" onClick={() => { setOpen(false); setNotice(null); }}>
              Keep my account
            </button>
          </div>
        </form>
      )}
      </div>
    </section>
  );
}


const CHECKOUT_MESSAGES: Record<string, NoticeData> = {
  email_verification_required: { tone: 'info', title: 'Verify your email first',
    body: 'Verify your account’s email address before starting a paid plan. You can send a verification email above.' },
  already_subscribed: { tone: 'info', title: 'This account already has a subscription',
    body: 'Use Manage billing to change it.' },
  subscription_unresolved: { tone: 'error', title: 'A previous subscription needs attention',
    body: 'Resolve it in Manage billing before starting a new one.' },
  billing_processing: { tone: 'info', title: 'Your payment is being confirmed',
    body: 'Paid access appears here once Stripe confirms the payment. Check back in a few minutes.' },
  billing_profile_unavailable: { tone: 'info', title: 'There’s no billing profile for this account yet',
    body: 'A billing profile is created when you start a paid plan.' },
  billing_unavailable: { tone: 'error', title: 'Billing is temporarily unavailable',
    body: 'Try again in a few minutes.' },
  untrusted_redirect: { tone: 'error', title: 'The billing page couldn’t be opened',
    body: 'Try again in a few minutes.' },
};

function BillingSection({ status, tier, emailVerified, onSessionEnded, checkoutReturn = null, onRefreshPlan }: {
  status: api.BillingStatus; tier: api.Entitlements['tier']; emailVerified: boolean | undefined; onSessionEnded: () => void;
  checkoutReturn?: CheckoutReturn; onRefreshPlan?: () => void;
}) {
  const [notice, setNotice] = useState<NoticeData | null>(null);
  const returned = checkoutReturnNotice(checkoutReturn, tier);
  const awaitingConfirmation = checkoutReturn === 'success' && tier === 'free';
  const [noticeRef, focusNotice] = useFocusOn<HTMLDivElement>();
  const checkout = usePendingGuard();
  const portal = usePendingGuard();
  const periodEnd = formatDate(status.current_period_end, true);
  const needsVerification = tier === 'free' && emailVerified === false;
  const paymentProblem = status.subscription_status === 'past_due' || status.subscription_status === 'unpaid';

  const go = (guard: ReturnType<typeof usePendingGuard>, start: (account: string) => Promise<api.ApiResult<string>>) =>
    () => void guard.run(async () => {
      setNotice(null);
      // Never started while the account is being confirmed, only for the account shown, and a Stripe page opened
      // for an account is never followed once that account stopped being established (accountCall).
      const result = await accountCall(start);
      if (!result) return;
      if (result.ok) { window.location.assign(result.data); return; }
      if (result.status === 401) { onSessionEnded(); return; }
      setNotice((result.code && CHECKOUT_MESSAGES[result.code]) || UNREACHABLE);
      focusNotice();
    });

  return (
    <section className="acct-section" aria-labelledby="acct-billing-heading" data-testid="billing-section">
      <h2 id="acct-billing-heading" className="acct-section-title" tabIndex={-1}>Plan and billing</h2>
      {returned && !notice && (
        <div data-testid="checkout-return">
          <Notice notice={returned} />
          {awaitingConfirmation && onRefreshPlan && (
            <div className="acct-actions acct-actions-return">
              <button type="button" className="acct-button acct-button-secondary acct-button-compact"
                      onClick={onRefreshPlan} data-testid="button-check-plan">Check my plan again</button>
            </div>
          )}
        </div>
      )}
      {tier === 'paid' && periodEnd && (
        <p className="acct-section-text" data-testid="billing-period">
          {status.cancel_at_period_end
            ? <>Your plan is set to end. The current billing period ends on {periodEnd}, and it won’t renew.</>
            : <>The current billing period ends on {periodEnd}.</>}
        </p>
      )}
      {paymentProblem && status.portal_available && (
        <p className="acct-section-text" data-testid="billing-payment-problem">Stripe couldn’t collect the last payment. Update your payment method in Manage billing.</p>
      )}
      {tier === 'free' && !awaitingConfirmation && (needsVerification
        ? <p className="acct-section-text" data-testid="billing-needs-verification">Verify your email address before starting a paid plan.</p>
        : <p className="acct-section-text" data-testid="billing-upgrade-note">Upgrading opens Stripe’s secure checkout, where you can review what Kalillac Premium costs before you pay. Paid access is added after Stripe confirms the payment, which can take a few minutes.</p>)}
      {notice && <Notice notice={notice} focusRef={noticeRef} />}
      {/* Just back from a paid Checkout: no second purchase is offered while Stripe confirms the first. */}
      {(status.portal_available || (tier === 'free' && !needsVerification && !awaitingConfirmation)) && (
        <div className="acct-actions">
          {tier === 'free' && !needsVerification && !awaitingConfirmation && (
            <button type="button" className="acct-button acct-button-primary" aria-disabled={checkout.pending || undefined}
                    onClick={go(checkout, api.startCheckout)} data-testid="button-upgrade">
              {checkout.pending && <Spinner />}{checkout.pending ? 'Opening checkout…' : 'Upgrade to Kalillac Premium'}
            </button>
          )}
          {status.portal_available && (
            <button type="button" className="acct-button acct-button-secondary" aria-disabled={portal.pending || undefined}
                    onClick={go(portal, api.openBillingPortal)} data-testid="button-manage-billing">
              {portal.pending && <Spinner />}{portal.pending ? 'Opening billing…' : 'Manage billing'}
            </button>
          )}
        </div>
      )}
    </section>
  );
}

/* --- routes ------------------------------------------------------------------------------------------------- */

export default function AccountPages() {
  const [location] = useLocation();
  switch (location) {
    case ACCOUNT_PATHS.signIn: return <SignInPage />;
    case ACCOUNT_PATHS.create: return <AuthoritativeRegistrationPage />;
    case ACCOUNT_PATHS.createConfirm: return <RegistrationConfirmPage />;
    case ACCOUNT_PATHS.overview: return <AccountOverviewPage />;
    case ACCOUNT_PATHS.recovery: return <RecoveryRequestPage />;
    case ACCOUNT_PATHS.recoveryConfirm: return <RecoveryConfirmPage />;
    case ACCOUNT_PATHS.verify: return <VerifyEmailPage />;
    case ACCOUNT_PATHS.premium: return <PremiumPage />;
    // Earlier staging documents named /account/billing as Stripe's return address; it is the overview.
    case ACCOUNT_PATHS.overview + '/billing':
      return <Redirect to={ACCOUNT_PATHS.overview + window.location.search} replace />;
    default: return <NotFound />;
  }
}

/* Approved default-off email-first flow, using the existing account components. */
function CreateEmailFirstPage({ verifyContract }: { verifyContract: () => Promise<boolean> }) {
  const [sent, setSent] = useState(false);
  const [unavailable, setUnavailable] = useState(false);
  const [notice, setNotice] = useState<NoticeData | null>(null);
  const [error, setError] = useState<string | null>(null);
  const emailRef = useRef<HTMLInputElement>(null);
  const submitted = useRef('');
  const alive = useRef(true);
  const [noticeRef, focusNotice] = useFocusOn<HTMLDivElement>();
  const [doneRef, focusDone] = useFocusOn<HTMLDivElement>();
  const { pending, run } = usePendingGuard();
  // Signed in already (asked here, on a fresh load too): the account, not registration.
  const { session } = useSession();
  const [, navigate] = useLocation();
  useEffect(() => {
    if (session.state === 'signed-in') navigate(ACCOUNT_PATHS.overview, { replace: true });
  }, [session, navigate]);
  const send = (resend: boolean) => {
    void run(async () => {
      const email = resend ? submitted.current : normalizedEmail(emailRef.current?.value ?? '');
      const problem = !email ? 'Enter your email address.' : Array.from(email).length > EMAIL_MAX || !V2_EMAIL_SHAPE.test(email) ? 'Enter an email address like name@example.com.' : null;
      setError(problem); setNotice(null);
      if (problem) { emailRef.current?.focus(); return; }
      if (!await verifyContract()) return;
      const result = await registrationApi.requestRegistration(email);
      if (!alive.current) return;
      if (result.ok) {
        submitted.current = email;
        setSent(true); focusDone(); return;
      }
      if (result.status === 404) { setUnavailable(true); return; }
      if (result.status === 422 && result.code === 'invalid_email') {
        setError('Enter an email address like name@example.com.'); emailRef.current?.focus(); return;
      }
      setNotice(result.status === 429
        ? { tone: 'error', title: 'Too many requests', body: waitPhrase(result.retryAfter) }
        : { tone: 'error', title: 'Your request could not be completed', body: 'Wait a moment, then try again.' });
      focusNotice();
    });
  };
  useEffect(() => { alive.current = true; return () => { alive.current = false; submitted.current = ''; }; }, []);
  if (unavailable) return <UnavailablePage note={NOTE_CREATE} />;
  return <AccountLayout title="Create an account" note={NOTE_CREATE}
      lede="Start with your email. Choose a password after opening your account link.">
    {notice && <Notice notice={notice} focusRef={noticeRef} />}
    {sent ? <div className="acct-state" ref={doneRef} tabIndex={-1} data-testid="registration-check-email">
      <p className="acct-state-title">Check your email</p>
      <p>If an email arrives, follow its guidance. Delivery can take a few minutes; check your spam folder too.</p>
      <p>A finish-registration link works once and expires after 24 hours. Opening it does not create an account or sign you in.</p>
      <div className="acct-actions">
        <button className="acct-button acct-button-secondary" type="button" disabled={pending} onClick={() => send(true)}>
          {pending ? 'Sending request…' : 'Send again'}
        </button>
        <button className="acct-link" type="button" disabled={pending} onClick={() => { setSent(false); setNotice(null); submitted.current = ''; }}>Use another address</button>
      </div>
      <p><Link href={ACCOUNT_PATHS.signIn} className="acct-link">Sign in</Link> or <Link href={ACCOUNT_PATHS.recovery} className="acct-link">use account recovery</Link> when available.</p>
    </div> : <form className="acct-form" noValidate aria-labelledby="acct-title" onSubmit={event => { event.preventDefault(); send(false); }}>
      <Field id="email" label="Email" kind="email" autoComplete="email" inputRef={emailRef} error={error} />
      <div className="acct-actions acct-actions-form"><SubmitButton pending={pending} idle="Continue with email" busy="Sending request…" /></div>
    </form>}
  </AccountLayout>;
}

function RegistrationConfirmPage() {
  const alive = useRef(true);
  useEffect(() => { alive.current = true; return () => { alive.current = false; }; }, []);
  const [stage, setStage] = useState<'form' | 'invalid' | 'done' | 'unavailable' | 'conflict'>('form');
  const [notice, setNotice] = useState<NoticeData | null>(null);
  const [errors, setErrors] = useState<{ password?: string | null; confirm?: string | null }>({});
  const passwordRef = useRef<HTMLInputElement>(null);
  const confirmRef = useRef<HTMLInputElement>(null);
  const [noticeRef, focusNotice] = useFocusOn<HTMLDivElement>();
  const [stateRef, focusState] = useFocusOn<HTMLDivElement>();
  const { pending, run } = usePendingGuard();
  const { initial, credential, isCurrent } = useCredential(useCallback((next: Credential) => {
    for (const ref of [passwordRef, confirmRef]) if (ref.current) ref.current.value = '';
    setErrors({}); setNotice(null); setStage(next.token ? 'form' : 'invalid');
  }, []));
  useEffect(() => {
    if (!initial) setStage('invalid');
  }, [initial, credential]);
  const authority = useRegistrationContract(Boolean(credential.current.token), 'email-first-v1');
  const submit = (event: FormEvent) => {
    event.preventDefault();
    void run(async () => {
      const password = passwordRef.current?.value ?? '';
      const confirm = confirmRef.current?.value ?? '';
      const problems = { password: newPasswordProblem(password),
        confirm: !confirm ? 'Enter the password again.' : confirm !== password ? 'The passwords do not match.' : null };
      setErrors(problems); setNotice(null);
      if (problems.password || problems.confirm) {
        focusFirstInvalid([[problems.password, passwordRef], [problems.confirm, confirmRef]]); return;
      }
      const taken = credential.current;
      if (!taken.token) { setStage('invalid'); focusState(); return; }
      if (!await authority.verify()) return;
      if (!alive.current || !isCurrent(taken)) return;
      const result = await registrationApi.confirmRegistration(taken.token, password);
      if (!alive.current || !isCurrent(taken)) return;
      if (result.ok || result.status === 400 || result.status === 409 || result.status === 404) {
        credential.current = { token: null, generation: taken.generation };
        for (const ref of [passwordRef, confirmRef]) if (ref.current) ref.current.value = '';
        setStage(result.ok ? 'done' : result.status === 409 ? 'conflict' : result.status === 404 ? 'unavailable' : 'invalid');
        focusState(); return;
      }
      if (result.status === 422) { setErrors({ password: 'Use 12–256 characters.' }); passwordRef.current?.focus(); return; }
      setNotice(result.status === 429
        ? { tone: 'error', title: 'Too many attempts', body: waitPhrase(result.retryAfter) }
        : result.code === 'registration_pending'
          ? { tone: 'info', title: 'Your link is still being prepared', body: 'Wait a moment, then try again with this link.' }
          : result.code === 'busy'
            ? { tone: 'info', title: 'Please try again shortly', body: 'Kalillac is busy. Your link is kept here so you can try again.' }
            : { tone: 'error', title: 'Registration is temporarily unavailable',
                body: 'Try again with this link. If you may have completed setup, try signing in or use recovery when available.' });
      focusNotice();
    });
  };
  if (credential.current.token && stage !== 'invalid' && authority.contract !== 'email-first-v1')
    return <RegistrationAuthorityState loading={authority.loading} retry={authority.reload} />;
  if (stage === 'unavailable') return <UnavailablePage note={NOTE_CREATE} />;
  return <AccountLayout title="Finish creating your account" note={NOTE_CREATE}
      lede="Choose a password for the email address proved by your link.">
    {stage === 'done' ? <div className="acct-state acct-state-success" ref={stateRef} tabIndex={-1} data-testid="registration-complete">
      <p className="acct-state-title">Your account is ready.</p><p>You have not been signed in. Continue to sign in with your email and new password.</p>
      <Link href={ACCOUNT_PATHS.signIn} className="acct-button acct-button-primary">Continue to sign in</Link>
    </div> : stage === 'conflict' ? <div className="acct-state" ref={stateRef} tabIndex={-1}>
      <p>This account is already registered. No new account was created by this attempt.</p>
      <Link href={ACCOUNT_PATHS.signIn} className="acct-link">Sign in</Link>
    </div> : stage === 'invalid' ? <div className="acct-state" ref={stateRef} tabIndex={-1} data-testid="registration-invalid">
      <p>This link is invalid, expired, replaced or already used.</p>
      <Link href={ACCOUNT_PATHS.create} className="acct-button acct-button-primary">Request a new link</Link>
    </div> : <>
      {notice && <Notice notice={notice} focusRef={noticeRef} />}
      <form className="acct-form" noValidate aria-labelledby="acct-title" onSubmit={submit}>
        <input type="text" name="username" autoComplete="username" hidden readOnly tabIndex={-1} aria-hidden="true" />
        <Field id="new-password" label="Password" kind="password" autoComplete="new-password" inputRef={passwordRef} error={errors.password} hint="Use 12–256 characters." />
        <Field id="confirm-password" label="Confirm password" kind="password" autoComplete="new-password" inputRef={confirmRef} error={errors.confirm} />
        <div className="acct-actions acct-actions-form"><SubmitButton pending={pending} idle="Create account" busy="Creating account…" /></div>
      </form>
    </>}
  </AccountLayout>;
}

/* Backend contract authority is requested on entry and again before each POST. */
function useRegistrationContract(enabled = true, required?: registrationApi.RegistrationContract) {
  const [contract, setContract] = useState<registrationApi.RegistrationContract | null>(null);
  const [loading, setLoading] = useState(enabled);
  const generation = useRef(0);
  const alive = useRef(false);
  const reload = useCallback(async () => {
    const current = ++generation.current;
    setContract(null); setLoading(true);
    const next = await registrationApi.registrationContract();
    if (!alive.current || current !== generation.current) return;
    setContract(next && (!required || next === required) ? next : null);
    setLoading(false);
  }, [required]);
  useEffect(() => {
    alive.current = true;
    if (enabled) void reload();
    const restored = (event: PageTransitionEvent) => { if (event.persisted && enabled) void reload(); };
    window.addEventListener('pageshow', restored);
    return () => { alive.current = false; ++generation.current; window.removeEventListener('pageshow', restored); };
  }, [enabled, reload]);
  const verify = async () => {
    const current = generation.current;
    const next = await registrationApi.registrationContract();
    if (!alive.current || current !== generation.current) return false;
    if (!contract || next !== contract || (required && next !== required)) {
      ++generation.current; setContract(null); setLoading(false); return false;
    }
    return true;
  };
  return { contract, loading, reload: () => void reload(), verify };
}

function RegistrationAuthorityState({ loading, retry }: { loading: boolean; retry: () => void }) {
  if (!loading) return <UnavailablePage note={NOTE_CREATE} retry={retry} />;
  return <AccountLayout title="Create an account" note={NOTE_CREATE}>
    <Pending label="Checking registration availability..." />
  </AccountLayout>;
}

function AuthoritativeRegistrationPage() {
  const authority = useRegistrationContract();
  // A customer already known to be signed in is never shown registration.
  const { presence } = useCustomerSession();
  if (presence === 'signed-in') return <Redirect to={ACCOUNT_PATHS.overview} replace />;
  if (!authority.contract) return <RegistrationAuthorityState loading={authority.loading} retry={authority.reload} />;
  return authority.contract === 'legacy-v1'
    ? <CreateAccountPage verifyContract={authority.verify} />
    : <CreateEmailFirstPage verifyContract={authority.verify} />;
}

/* --- Kalillac Premium: what it includes -----------------------------------------------------------------------
   Reached from Explore Kalillac Premium (the account page, the chat's reasoning-mode note and its file menu), by
   anyone, signed in or not. Every capability and allowance comes from this deployment (GET /api/plan and the
   account's plan); nothing is shown that the server did not state, and no price is shown: none is configured in
   the application, and Stripe's checkout shows it before any payment. The upgrade itself stays in Plan and
   billing on the account page, unchanged. */

const NOTE_PREMIUM: Note = {
  title: 'About the price',
  body: 'Upgrading opens Stripe’s secure checkout, which shows the price before you pay. Paid access is added after Stripe confirms the payment.',
};

const FORMAT_LABELS: Record<string, string> = {
  docx: 'Word', xlsx: 'Excel', pptx: 'PowerPoint', pdf: 'PDF', md: 'Markdown', csv: 'CSV',
  txt: 'text', json: 'JSON', png: 'PNG', jpg: 'JPEG', jpeg: 'JPEG', webp: 'WebP', gif: 'GIF',
};
const IMAGE_TYPES = ['png', 'jpg', 'jpeg', 'webp', 'gif'];
const MODE_LABELS: Record<string, string> = { quick: 'Quick', balanced: 'Balanced', deep: 'Deep' };

function listed(items: string[]): string {
  const unique = items.filter((item, index) => items.indexOf(item) === index);
  if (unique.length < 2) return unique.join('');
  return `${unique.slice(0, -1).join(', ')} and ${unique[unique.length - 1]}`;
}

function uploadKinds(types: string[]): string {
  const documents = types.filter((type) => !IMAGE_TYPES.includes(type)).map((type) => FORMAT_LABELS[type] ?? type.toUpperCase());
  const images = types.some((type) => IMAGE_TYPES.includes(type));
  return listed(images ? [...documents, 'images'] : documents);
}

function PremiumPage() {
  const heading = usePageHeading();
  const { session, context } = useSession();
  const [facts, setFacts] = useState<Loadable<api.PlanFacts>>({ state: 'loading' });
  const [tier, setTier] = useState<'free' | 'paid' | null>(null);
  useEffect(() => {
    let alive = true;
    void api.getPlanFacts().then((found) => {
      if (alive) setFacts(found ? { state: 'ready', value: found } : { state: 'error' });
    });
    return () => { alive = false; };
  }, []);
  useEffect(() => {
    setTier(null);                       // A plan shown belongs to the account context it was read for, never the next.
    if (session.state !== 'signed-in') return;
    let alive = true;
    void accountCall((account) => api.getEntitlements(undefined, account)).then((result) => {
      if (alive && result && result.ok) setTier(result.data.tier);
    });
    return () => { alive = false; };
  }, [session.state, context]);

  const plan = facts.state === 'ready' ? facts.value : null;
  const files = plan?.files ?? null;
  const premiumFiles = files !== null && files.tier === 'paid';
  // Deep is advertised only when the plan facts both offer it and reserve it for Premium.
  const deep = !!plan?.reasoning && plan.reasoning.modes.includes('deep') && plan.reasoning.premiumOnly.includes('deep');
  const freeModes = plan?.reasoning ? plan.reasoning.modes.filter((mode) => !plan.reasoning!.premiumOnly.includes(mode)) : [];
  const createNames = files ? listed(files.createFormats.map((format) => FORMAT_LABELS[format] ?? format.toUpperCase())) : '';

  let status: ReactNode;
  if (session.state === 'loading' || (session.state === 'signed-in' && tier === null)) {
    status = <p className="acct-quiet-inline">Checking your plan…</p>;
  } else if (session.state === 'signed-in' && tier === 'paid') {
    status = (
      <div className="premium-status premium-status-paid" data-testid="premium-status">
        <p className="premium-status-title">You have Kalillac Premium.</p>
        <div className="acct-actions">
          <a className="acct-button acct-button-primary" href={CHAT_PATH} data-testid="link-premium-open-chat">Open the chat</a>
          <Link href={`${ACCOUNT_PATHS.overview}?show=billing`} className="acct-button acct-button-secondary" data-testid="link-premium-billing">Manage billing</Link>
        </div>
      </div>
    );
  } else if (session.state === 'signed-in') {
    status = (
      <div className="premium-status" data-testid="premium-status">
        <p className="premium-status-title">You’re on the Free plan.</p>
        <div className="acct-actions">
          <Link href={`${ACCOUNT_PATHS.overview}?show=billing`} className="acct-button acct-button-primary" data-testid="link-premium-upgrade">Upgrade to Kalillac Premium</Link>
          <a className="acct-link" href={CHAT_PATH} data-testid="link-premium-chat">Back to the chat</a>
        </div>
      </div>
    );
  } else if (session.state === 'signed-out') {
    status = (
      <div className="premium-status" data-testid="premium-status">
        <p className="premium-status-title">Premium is part of a Kalillac account.</p>
        <div className="acct-actions">
          <Link href={ACCOUNT_PATHS.create} className="acct-button acct-button-primary" data-testid="link-premium-create">Create an account</Link>
          <Link href={signInFor(ACCOUNT_PATHS.premium)} className="acct-button acct-button-secondary" data-testid="link-premium-sign-in">Sign in</Link>
        </div>
      </div>
    );
  } else {
    status = null;   // Accounts unavailable or unreachable: the plan facts below still stand on their own.
  }

  const features: { key: string; title: string; text: string; icon: ReactNode }[] = [];
  if (deep) {
    features.push({ key: 'deep', title: 'Deep reasoning',
      text: 'More reasoning effort for demanding work: complex programming, mathematical reasoning and multi-step analysis. Choose Deep in the chat when a question calls for it.',
      icon: <svg {...PREMIUM_ICON_PROPS}><path d="M12 3l8 4-8 4-8-4z"/><path d="M4 12l8 4 8-4"/><path d="M4 17l8 4 8-4"/></svg> });
  }
  if (premiumFiles && files) {
    features.push({ key: 'create', title: 'Create documents',
      text: `Ask for a file in the chat, or choose one from the + menu, and Kalillac creates it for you to download: ${createNames}.`,
      icon: <svg {...PREMIUM_ICON_PROPS}><path d="M14 3H7a2 2 0 0 0-2 2v14a2 2 0 0 0 2 2h10a2 2 0 0 0 2-2V8z"/><path d="M14 3v5h5"/><path d="M12 11v6"/><path d="M9 14h6"/></svg> });
    features.push({ key: 'files', title: 'Work with your files',
      text: `Upload ${uploadKinds(files.uploadTypes)} (up to ${files.uploadMaxMb} MB each) and ask Kalillac to summarize, analyze or revise them.`,
      icon: <svg {...PREMIUM_ICON_PROPS}><path d="M12 15V4"/><path d="m7 9 5-5 5 5"/><path d="M5 15v3a2 2 0 0 0 2 2h10a2 2 0 0 0 2-2v-3"/></svg> });
  }

  type Row = { key: string; label: string; free: ReactNode; premium: ReactNode };
  const rows: Row[] = [];
  const no = <span className="premium-no">Not included</span>;
  if (plan && plan.daily.free !== null && plan.daily.premium !== null) {
    rows.push({ key: 'daily', label: 'Responses per day', free: plan.daily.free.toLocaleString('en-US'),
                premium: plan.daily.premium.toLocaleString('en-US') });
  }
  if (plan?.reasoning && plan.reasoning.premiumOnly.length) {
    rows.push({ key: 'modes', label: 'Reasoning modes', free: listed(freeModes.map((mode) => MODE_LABELS[mode] ?? mode)),
                premium: listed(plan.reasoning.modes.map((mode) => MODE_LABELS[mode] ?? mode)) });
  }
  if (premiumFiles && files) {
    rows.push({ key: 'create', label: 'Create downloadable files', free: no, premium: createNames });
    rows.push({ key: 'upload', label: 'Upload files', free: no,
                premium: `${uploadKinds(files.uploadTypes)}, up to ${files.uploadMaxMb} MB each` });
    rows.push({ key: 'storage', label: 'File storage', free: no,
                premium: `${files.storageMb.toLocaleString('en-US')} MB; each file available for ${files.keptDays} days` });
  }

  /* The hero says only what the validated plan facts establish (the same facts as the cards and the table below).
     While they are loading, or when they could not be read or were malformed, it names the membership and claims
     nothing about it. */
  let lede: { basis: 'reasoning-and-files' | 'files' | 'reasoning' | 'comparison' | 'neutral'; text: string };
  if (deep && premiumFiles) {
    lede = { basis: 'reasoning-and-files', text: 'More reasoning effort for hard problems, and real files: documents Kalillac creates for you, and files you bring to it.' };
  } else if (premiumFiles) {
    lede = { basis: 'files', text: 'Real files in the chat: documents Kalillac creates for you, and files you bring to it.' };
  } else if (deep) {
    lede = { basis: 'reasoning', text: 'More reasoning effort for hard problems: complex programming, mathematical reasoning and multi-step analysis.' };
  } else if (rows.length > 0) {
    lede = { basis: 'comparison', text: 'Kalillac’s paid membership. The comparison below shows how it differs from the Free plan.' };
  } else {
    lede = { basis: 'neutral', text: 'Kalillac’s paid membership.' };
  }

  return (
    <main className="acct premium-page" id="main">
      <div className="premium" data-testid="premium-page">
        <section className="premium-hero" aria-labelledby="acct-title">
          <div className="premium-frame premium-hero-inner">
            <div className="premium-hero-copy">
              <span className="eyebrow eyebrow-on-dark">Membership</span>
              <h1 className="acct-title premium-title" id="acct-title" ref={heading} tabIndex={-1}>Kalillac <span className="premium-title-accent">Premium</span></h1>
              <p className="premium-lede" data-testid="premium-lede" data-basis={lede.basis}>{lede.text}</p>
              {status}
            </div>
            <div className="premium-card" data-testid="premium-card">
              <div className="premium-card-top">
                <span className="premium-card-mark" aria-hidden="true"><svg {...PREMIUM_ICON_PROPS}><path d="M12 3l2.6 5.3 5.9.9-4.3 4.1 1 5.8-5.2-2.7-5.2 2.7 1-5.8-4.3-4.1 5.9-.9z"/></svg></span>
                <span className="premium-card-name">Kalillac Premium</span>
                <span className="premium-card-tag">Membership</span>
              </div>
              {features.length > 0 && (
                <ul className="premium-card-list" aria-label="Included with Premium">
                  {features.map((item) => (
                    <li key={item.key}><svg {...PREMIUM_ICON_PROPS}><path d="m5 12.5 4.5 4.5L19 7.5"/></svg>{item.title}</li>
                  ))}
                </ul>
              )}
              <div className="premium-price" data-testid="premium-price">
                <h2>{NOTE_PREMIUM.title}</h2>
                <p>{NOTE_PREMIUM.body}</p>
              </div>
            </div>
          </div>
        </section>

        <div className="premium-frame premium-sections">
          {facts.state === 'loading' && <Pending label="Loading what Premium includes…" />}
          {facts.state === 'error' && (
            <p className="acct-inline-problem" data-testid="premium-facts-error">What Premium includes couldn’t be loaded. Please reload the page.</p>
          )}
          {features.length > 0 && (
            <section className="premium-section" aria-labelledby="premium-adds-heading">
              <div className="premium-section-head">
                <span className="eyebrow">What you get</span>
                <h2 id="premium-adds-heading" className="premium-h2">What Premium adds</h2>
              </div>
              <ul className="premium-features" data-testid="premium-features">
                {features.map((item) => (
                  <li key={item.key} className="premium-feature" data-testid={`premium-feature-${item.key}`}>
                    <span className="acct-premium-icon">{item.icon}</span>
                    <span><strong>{item.title}</strong><span className="premium-feature-text">{item.text}</span></span>
                  </li>
                ))}
              </ul>
            </section>
          )}
          {premiumFiles && FILES_OFFERED && (
            <section className="premium-section premium-samples" aria-labelledby="premium-samples-heading" data-testid="premium-samples">
              <SampleGallery titleAs="h3" heading={<h2 id="premium-samples-heading" className="m-gallery-title">See what Kalillac can create</h2>} />
            </section>
          )}
          {rows.length > 0 && (
            <section className="premium-section premium-compare" aria-labelledby="premium-compare-heading">
              <div className="premium-section-head">
                <span className="eyebrow">Compare</span>
                <h2 id="premium-compare-heading" className="premium-h2">Free and Premium</h2>
              </div>
              <div className="premium-table-wrap">
                <table className="premium-table" data-testid="premium-table">
                  <thead><tr><th scope="col"><span className="sr-only">Feature</span></th><th scope="col">Free</th><th scope="col">Premium</th></tr></thead>
                  <tbody>
                    {rows.map((row) => (
                      <tr key={row.key} data-testid={`premium-row-${row.key}`}>
                        <th scope="row">{row.label}</th><td>{row.free}</td><td>{row.premium}</td>
                      </tr>
                    ))}
                  </tbody>
                </table>
              </div>
              {plan && plan.daily.anonymous !== null && (
                <p className="acct-section-text premium-footnote">Without an account: {plan.daily.anonymous.toLocaleString('en-US')} responses a day in a temporary chat. Daily allowances reset at midnight UTC.</p>
              )}
              {files && !files.inSpaces && (
                <p className="acct-section-text premium-footnote">Files work in the ordinary chat. They aren’t available inside Spaces yet.</p>
              )}
            </section>
          )}
        </div>
      </div>
    </main>
  );
}
