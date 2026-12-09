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
import { type FormEvent, type MouseEvent as ReactMouseEvent, type ReactNode, type RefObject, useCallback, useEffect, useId, useLayoutEffect, useRef, useState } from 'react';
import { Link, Redirect, useLocation } from 'wouter';
import {
  AlignJustify, AlignLeft, ArrowLeft, ArrowRight, CalendarClock, Check, CircleAlert, Clock3, CreditCard, Crown, Download, FolderOpen,
  HardDrive, LayoutGrid, Layers, ListTree, LockKeyhole, LogIn, LogOut, MessageSquare, MessageSquareText, RefreshCw, Scale, Search, SearchX, ShieldCheck,
  SlidersHorizontal, Sparkles, Trash2, UserRound, X, Zap,
} from 'lucide-react';
import NotFound from '@/pages/not-found';
import * as api from './account-api';
import * as registrationApi from './registration-api';
import { ACCOUNT_PATHS, CHAT_PATH, SECTION_PATHS, type SectionId, sectionAt, signInDestination, signInFor } from './account-routes';
import {
  type Arrangement, type Choice, ChoiceCards, DEFAULT_ARRANGEMENT, FILE_GROUP_LABELS, type FileGroup, type FileOrigin,
  type FileSort, type FileState, Meter,
  type MeterTone, SORT_LABELS, Status, type StatusTone, arrangeFiles, count, day, daysUntil, fileKind, fileSize, groupsPresent, initialOf, resetPhrase,
} from './dashboard-parts';
import { chatHref, currentSession, markSignedIn, markSignedOut, registerSignOut, reportSession, takeArrival, useCustomerSession } from '@/customer-session';
import { type Appearance, useAppearance } from '@/appearance';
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
  /* Called at every change of the value, however it was made: typing, a paste, or a browser's or password manager's
     autofill (which reports input, change or both, so this must be safe to call twice for one change). */
  onEdit?: () => void;
};

function Field({ id, label, kind, autoComplete, inputRef, error, hint, onEdit }: FieldProps) {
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
          onInput={onEdit} onChange={onEdit}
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
function ConfirmDialog({ open, title, children, confirmLabel, busyLabel, pending, error, onConfirm, onCancel, onWithdraw, testid,
                         mark, cancelTestid = 'button-cancel-delete-file', confirmTestid = 'button-confirm-delete-file' }: {
  open: boolean; title: string; children: ReactNode; confirmLabel: string; busyLabel: string; pending: boolean;
  error: NoticeData | null; onConfirm: () => void; onCancel: () => void; onWithdraw: () => void; testid: string;
  /* The mark above the title (a file deletion's bin when not given), and the two buttons' test ids. */
  mark?: ReactNode; cancelTestid?: string; confirmTestid?: string;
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
          {mark ?? (
            <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth={1.9} strokeLinecap="round" strokeLinejoin="round" focusable="false">
              <path d="M4 7h16"/><path d="M9 7V5a1 1 0 0 1 1-1h4a1 1 0 0 1 1 1v2"/><path d="M6 7l1 12a2 2 0 0 0 2 2h6a2 2 0 0 0 2-2l1-12"/><path d="M10 11v6"/><path d="M14 11v6"/>
            </svg>
          )}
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
                  aria-disabled={pending || undefined} data-testid={cancelTestid}>Cancel</button>
          <button type="button" className="acct-button acct-button-destructive" onClick={confirm}
                  aria-disabled={pending || undefined} data-testid={confirmTestid}>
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

/* The dashboard section the address names, or the overview for any other account address. */
function currentSectionPath(): string {
  return sectionAt(window.location.pathname) ? window.location.pathname : ACCOUNT_PATHS.overview;
}

/* The deployment's public plan facts (GET /api/plan: daily allowances and how long files are kept), asked once per page
   load and only once an account is shown. They describe this deployment's plans, never the account: account-neutral,
   so they are not an account read. Anything not clearly answered is simply not used. */
let planFactsAsked: Promise<api.PlanFacts | null> | null = null;

/* Shared by the dashboard and the Premium page. An answer that could not be read is not kept: the next page to ask
   asks again. */
function askPlanFacts(): Promise<api.PlanFacts | null> {
  planFactsAsked ??= api.getPlanFacts().then((found) => {
    if (!found) planFactsAsked = null;
    return found;
  });
  return planFactsAsked;
}

function usePlanFacts(enabled: boolean): api.PlanFacts | null {
  const [facts, setFacts] = useState<api.PlanFacts | null>(null);
  useEffect(() => {
    if (!enabled) return;
    let alive = true;
    void askPlanFacts().then((found) => { if (alive) setFacts(found); });
    return () => { alive = false; };
  }, [enabled]);
  return facts;
}

/* A checkout the server refused because the account's address isn't verified (email_verification_required; 2026-12-05
   billing-state lifecycle correction). Kept by the account page, which holds the session and every section's state and
   outlives the dashboard: a check (another window's sign-in or sign-out, a return to the page, the server saying the
   account changed) may replace the dashboard with the page's neutral state and show it again, and the refusal stays.
   - It belongs to the account it was given for (sameAccount) and the context it was given in. While it stands, the
     page shows the address as not verified, whatever the account read said before.
   - Only a session answer for that account, in a later context, saying email_verified: true ends it. Every check moves
     the account epoch on before it asks, and a refusal is recorded only when no check began while its request was on
     its way (accountCall), so an answer shown in a later context was asked after the refusal; superseded and late
     answers never reach the page (the latest check wins). An answer that says false, or nothing, leaves it standing.
   - Nothing is shown while the account is uncertain (there is no dashboard then), and never for another account. A
     confirmed sign-out, or a session answer naming another account, ends it. Memory only: a new page load reads afresh. */
function useVerificationRefusal(session: SessionState, context: number) {
  const [refusal, setRefusal] = useState<{ user: api.AccountUser; context: number } | null>(null);
  const signedIn = session.state === 'signed-in' ? session.user : null;
  const standing = refusal && signedIn && sameAccount(refusal.user, signedIn) ? refusal : null;
  const verifiedSince = !!standing && context > standing.context && signedIn?.email_verified === true;
  useEffect(() => {
    if (!refusal) return;
    if (session.state === 'signed-out' || (signedIn && (!sameAccount(refusal.user, signedIn) || verifiedSince))) setRefusal(null);
  }, [refusal, session.state, signedIn, verifiedSince]);
  const record = useCallback((user: api.AccountUser, askedIn: number) => {
    // Only for the account and context the page still shows, with no check under way.
    if (accountCheckPending() || askedIn !== context || !signedIn || !sameAccount(user, signedIn)) return;
    setRefusal({ user, context: askedIn });
  }, [context, signedIn]);
  return { refused: !!standing && !verifiedSince, record };
}

/* The verification email request (POST email-verification/request; 2026-12-05 verification request lifecycle), asked
   for from the overview or from Plan & billing. Kept by the account page, beside the refusal: the page holds the session
   and stays mounted across sections and across the dashboard's replacement during an account check.
   - One request at a time per account for as long as this page is open: the overview and Plan & billing share it, and
     neither a check that confirms the same account again nor a rebuilt dashboard forgets one still on its way. It is
     a guard in this page only: the server alone decides what is sent, to whom and how often (other windows, other
     browsers and its own rate limits are its business, not this page's).
   - Each request releases only its own guard, however it ends (an answer, success or failure, or an unexpected
     exception from the client), so an older request's end can never free a newer one's.
   - Nothing is sent while the account is uncertain (a check under way) or with no account established.
   - Its answer is used as every account answer is (accountCall): only while the context it was asked in is still the
     one shown. Then it is shown where it was asked for, with focus, as before, and only for the account it was sent
     for. Overtaken by a check (or by another account), it releases its guard and changes nothing else: the newer check
     decides what is shown, and another account's page never shows it. Another account or a confirmed sign-out forgets
     a shown answer. Memory only.
   - An unexpected exception (2026-12-05) is caught here, never left unhandled. The request may have reached the
     server, so the page doesn't say it wasn't sent: in a context still current it says the request couldn't be
     confirmed (fixed wording, nothing from the exception); otherwise nothing. It is never tried again by itself. */
const VERIFICATION_UNCONFIRMED: NoticeData = {
  tone: 'error', title: 'Your request couldn’t be confirmed',
  body: 'A verification email may already be on its way. Check your inbox before you ask for another.',
};
type VerificationFrom = 'overview' | 'billing';
type VerificationAnswer = { account: string | null; from: VerificationFrom; notice: NoticeData; focus: number };

function useVerificationRequest(session: SessionState, sessionEnded: () => void) {
  const outstanding = useRef(new Map<string, object>());          // Account -> its request's own token.
  const [pendingAccounts, setPendingAccounts] = useState<ReadonlySet<string>>(() => new Set());
  const [answer, setAnswer] = useState<VerificationAnswer | null>(null);
  const focusCount = useRef(0);
  const shownId = session.state === 'signed-in' ? session.user.id : null;
  useEffect(() => {
    if (!answer) return;
    if (session.state === 'signed-out' || (session.state === 'signed-in' && answer.account !== shownId)) setAnswer(null);
  }, [answer, session.state, shownId]);
  const request = useCallback(async (from: VerificationFrom) => {
    if (accountCheckPending()) return;                            // Identity uncertain: nothing is sent.
    const account = accountCheck.account;
    if (account !== null && outstanding.current.has(account)) return;   // One at a time for this account.
    const mine = {};
    if (account !== null) {
      outstanding.current.set(account, mine);
      setPendingAccounts(new Set(outstanding.current.keys()));
    }
    // accountCall decides before anything is awaited, so the request is made for this same account (or not at all),
    // and it settles once the request has ended, whether or not its answer may still be used.
    const asked = accountContext();
    let result: api.ApiResult<null> | null;
    try {
      result = await accountCall((account) => api.requestVerification(account));
    } catch {
      // Its outcome is unknown: said only while the context it was asked in is still the one shown.
      result = null;
      if (stillCurrent(asked)) setAnswer({ account, from, notice: VERIFICATION_UNCONFIRMED, focus: ++focusCount.current });
    } finally {
      if (account !== null && outstanding.current.get(account) === mine) {
        outstanding.current.delete(account);
        setPendingAccounts(new Set(outstanding.current.keys()));
      }
    }
    if (!result) return;                                          // Superseded (or ended unexpectedly, above).
    if (!result.ok && result.status === 401) { sessionEnded(); return; }
    const notice: NoticeData = result.ok
      ? { tone: 'success', title: 'Verification email requested',
          body: 'If it can be delivered, a link will arrive at your account address shortly. It expires after 24 hours.' }
      : result.status === 429 ? { tone: 'error', title: 'Too many requests', body: waitPhrase(result.retryAfter) }
      : result.status === 404 ? { tone: 'info', title: 'Email verification isn’t available right now' }
      : UNREACHABLE;
    setAnswer({ account, from, notice, focus: ++focusCount.current });
  }, [sessionEnded]);
  return { pending: shownId !== null && pendingAccounts.has(shownId), answer, request };
}

function AccountOverviewPage() {
  const [, navigate] = useLocation();
  const { session, context, reload, setSession } = useSession();
  const verificationRefusal = useVerificationRefusal(session, context);
  // A saved display name replaces the one shown, for this same signed-in answer only.
  const nameSaved = useCallback((name: string) => {
    setSession(shown => shown.state === 'signed-in' ? { ...shown, user: { ...shown.user, display_name: name } } : shown);
  }, [setSession]);
  // Saved preferences (Phase 4C.3) replace the shown ones, for this same signed-in answer only.
  const preferencesSaved = useCallback((saved: api.AccountPreferences) => {
    setSession(shown => shown.state === 'signed-in' ? { ...shown, preferences: saved } : shown);
  }, [setSession]);
  // Read once, without side effects; the query is then removed so a reload or a shared address does not repeat the
  // notice. Stripe's return and the chat's Billing open Plan & billing, at its own address.
  const [checkoutReturn] = useState(() => checkoutReturnFrom(window.location.search));
  // From the chat: the Space and conversation to return to, and whether Billing was asked for.
  const [showBilling] = useState(() => takeArrival(window.location.search).billing);
  useEffect(() => {
    // Through the router (an account path, so the page stays mounted); the only raw history change on these
    // pages remains the token-fragment scrub.
    if (!window.location.search) return;
    navigate(checkoutReturn || showBilling ? SECTION_PATHS.subscription : currentSectionPath(), { replace: true });
  }, [navigate, checkoutReturn, showBilling]);
  const [plan, setPlan] = useState<Loadable<api.Entitlements>>({ state: 'loading' });
  const [billing, setBilling] = useState<Loadable<api.BillingStatus>>({ state: 'loading' });
  const [security, setSecurity] = useState<Loadable<api.AccountSecurity>>({ state: 'loading' });
  // Once ready: the allowance, 'not-enforced' (none applies here), or null (the server reports none).
  const [usage, setUsage] = useState<Loadable<api.DailyAllowance | 'not-enforced' | null>>({ state: 'loading' });

  const sessionEnded = useCallback(() => {
    markSignedOut();
    carryNotice(SESSION_ENDED);
    navigate(signInFor(currentSectionPath()), { replace: true });
  }, [navigate]);
  const verificationRequest = useVerificationRequest(session, sessionEnded);

  /* Phase 4C.2 account-request ownership: every read below is made for the account of the current account context
     and answered by the server for that account only (accountCall). An answer from a superseded context changes
     nothing, not even into an error: the context that superseded it reads again, or the page is replaced. */
  // Returns whether the account context it was asked in is still the one shown (so a read that follows it may go).
  const loadPlan = useCallback(async (): Promise<boolean> => {
    setPlan({ state: 'loading' });
    const result = await accountCall((account) => api.getEntitlements(undefined, account));
    if (!result) return false;
    if (result.ok) setPlan({ state: 'ready', value: result.data });
    else if (result.status === 401) { sessionEnded(); return false; }
    else setPlan({ state: 'error' });
    return true;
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

  // Offered only where the server provides them; anything but a clear answer shows none. What is shown instead says
  // which it is (2026-12-05): still loading; not offered here (404, or 403 for an account whose state refuses it);
  // or a read that failed and can be tried again. None of the three shows a security action.
  const loadSecurity = useCallback(async () => {
    setSecurity({ state: 'loading' });
    const result = await accountCall((account) => api.getAccountSecurity(account));
    if (!result) return;
    if (result.ok) setSecurity({ state: 'ready', value: result.data });
    else if (result.status === 401) sessionEnded();
    else if (result.status === 404 || result.status === 403) setSecurity({ state: 'unavailable' });
    else setSecurity({ state: 'error' });
  }, [sessionEnded]);

  // Today's responses (Phase 4C.3): the server's own allowance figures for this account, shown as given.
  const loadUsage = useCallback(async () => {
    setUsage({ state: 'loading' });
    const result = await accountCall((account) => api.getUsage(account));
    if (!result) return;
    if (result.ok) setUsage({ state: 'ready', value: result.data });
    else if (result.status === 401) sessionEnded();
    // 404: not offered here; 403: the account's state refuses it (a quarantined account), never a figure.
    else if (result.status === 404 || result.status === 403) setUsage({ state: 'unavailable' });
    else setUsage({ state: 'error' });
  }, [sessionEnded]);

  useEffect(() => {
    // Not (or no longer) a confirmed signed-in session: what was loaded for one is forgotten, never shown again.
    if (session.state !== 'signed-in') {
      setPlan({ state: 'loading' });
      setBilling({ state: 'loading' });
      setSecurity({ state: 'loading' });
      setUsage({ state: 'loading' });
    }
    if (session.state === 'signed-out') {
      navigate(signInFor(showBilling ? SECTION_PATHS.subscription : currentSectionPath()), { replace: true });
    }
    // Each account context (a session answer, or the same account confirmed again) reads its own sections. At most
    // four at once, as before Phase 4C.3: today's responses follow the plan's answer (and the stored-file space follows
    // the file list), so a dashboard never holds every connection a browser allows a host over HTTP/1.1 while the
    // customer's other Kalillac windows need one. A superseded context's chain stops at its own answer.
    if (session.state === 'signed-in') {
      void loadPlan().then((current) => { if (current) void loadUsage(); });
      void loadBilling(); void loadSecurity();
    }
  }, [session.state, context, navigate, loadPlan, loadBilling, loadSecurity, loadUsage, showBilling]);

  let body: ReactNode;
  let lede: ReactNode;
  const dashboard = session.state === 'signed-in';
  if (session.state === 'loading' || session.state === 'signed-out') body = <Pending label="Loading your account…" />;
  else if (session.state === 'unavailable') return <UnavailablePage note={NOTE_OVERVIEW} />;
  else if (session.state === 'error') body = <Unreachable onRetry={() => void reload()} />;
  else {
    lede = FILES_OFFERED ? 'Your membership, files and settings, in one place.' : 'Your membership and settings, in one place.';
    body = <Dashboard user={session.user} context={context} plan={plan} billing={billing} security={security} usage={usage}
                      onRetryPlan={() => void loadPlan()} onRetryBilling={() => void loadBilling()}
                      onRetryUsage={() => void loadUsage()} onRetrySecurity={() => void loadSecurity()}
                      onSessionEnded={sessionEnded}
                      checkoutReturn={checkoutReturn} preferences={session.preferences}
                      onPreferencesSaved={preferencesSaved}
                      onRefreshPlan={() => { void loadPlan(); void loadBilling(); }} onNameSaved={nameSaved}
                      verificationRefused={verificationRefusal.refused} onVerificationRefused={verificationRefusal.record}
                      verificationRequest={verificationRequest} />;
  }

  return (
    <AccountLayout title="Your account" lede={lede} note={NOTE_OVERVIEW} wide={dashboard}>
      {body}
    </AccountLayout>
  );
}

/* An email address that wraps, when it has to, before its "@" and after its dots: never inside a word of the domain.
   The text (textContent) stays exactly the address; <wbr> adds only break opportunities. */
function breakableEmail(email: string): ReactNode {
  const at = email.lastIndexOf('@');
  if (at <= 0) return email;
  const domain = email.slice(at + 1).split('.');
  return <>{email.slice(0, at)}<wbr />@{domain.map((part, i) => <span key={i}>{i > 0 && <>.<wbr /></>}{part}</span>)}</>;
}

/* Something that couldn't be loaded: what failed, in words, and one clear way to try again. */
function Problem({ children, onRetry, testid, retryTestid, retryRef }: {
  children: ReactNode; onRetry: () => void; testid: string; retryTestid?: string; retryRef?: RefObject<HTMLButtonElement | null>;
}) {
  return (
    <div className="dash-problem">
      <CircleAlert size={17} strokeWidth={2} className="dash-problem-icon" aria-hidden="true" />
      <p className="dash-problem-text" data-testid={testid}>{children}</p>
      <button type="button" className="acct-button acct-button-secondary acct-button-compact dash-retry" onClick={onRetry}
              ref={retryRef} data-testid={retryTestid}>
        <RefreshCw size={15} strokeWidth={2} aria-hidden="true" />Try again
      </button>
    </div>
  );
}

/* A paid membership and the deletion request, said beside the action itself with the way to Plan & billing (Phase 4C.3
   refinement). The server refuses a deletion request while the subscription can still charge (409
   billing_resolution_required: kalillac_billing/closure.py), so a membership that renews is cancelled first; one set to
   end no longer stands in the way. The request itself changes nothing at Stripe. */
function MembershipContinues({ membership, testid }: { membership: Membership; testid: string }) {
  return (
    <div className="dash-continues" data-testid="deletion-subscription">
      <CircleAlert size={18} strokeWidth={2} className="dash-continues-icon" aria-hidden="true" />
      <div>
        <p className="dash-continues-title">{membership.ending && membership.periodEnd
          ? 'Your Kalillac Premium membership is set to end' : 'Cancel Kalillac Premium first'}</p>
        <p className="dash-continues-text" data-testid={testid}>
          {membership.ending && membership.periodEnd
            ? `It’s already set to end on ${membership.periodEnd}, so you can request deletion. Requesting deletion doesn’t change billing.`
            : 'This account can’t be deleted while Kalillac Premium can still charge. Cancel it first in Plan & billing; once it’s set to end, you can request deletion.'}
        </p>
        <Link href={SECTION_PATHS.subscription} className="acct-link" data-testid="link-deletion-billing">Go to Plan &amp; billing</Link>
      </div>
    </div>
  );
}

/* --- the dashboard's sections (Phase 4C.3) ------------------------------------------------------------------------
   Overview, Personalization, My Files, Plan & billing, Privacy & data and Security, each at its own address
   (account-routes.ts SECTION_PATHS), so Back, Forward, reload and a bookmark return to it. A section is chosen from a
   navigation list of ordinary links; the current one is marked aria-current="page". Every section stays mounted
   (hidden when it is not the one shown), so a section's state -- a typed password, the loaded file list and its
   search, a notice -- survives a change of section and nothing is asked of the server twice. After a change of
   section (a link, Back or Forward) focus moves to the new section's heading, as each account page's heading takes
   it when the page opens. */

const NAV_ICON = { size: 18, strokeWidth: 1.9, 'aria-hidden': true } as const;
const CARD_ICON = { size: 18, strokeWidth: 1.9, 'aria-hidden': true } as const;

const SECTIONS: Record<SectionId, { label: string; heading: string; lede: string | null; icon: ReactNode }> = {
  overview: { label: 'Overview', heading: 'Overview', lede: null, icon: <LayoutGrid {...NAV_ICON} /> },
  personalization: { label: 'Personalization', heading: 'Personalization',
    lede: 'Choices saved to your account, and how Kalillac looks in this browser.', icon: <UserRound {...NAV_ICON} /> },
  files: { label: 'My Files', heading: 'My Files',
    lede: 'Files you attach and documents Kalillac creates are kept in your account, even when the conversation was temporary.',
    icon: <FolderOpen {...NAV_ICON} /> },
  subscription: { label: 'Plan & billing', heading: 'Plan & billing',
    lede: 'Your plan, its renewal and how it’s billed.', icon: <CreditCard {...NAV_ICON} /> },
  privacy: { label: 'Privacy & data', heading: 'Privacy & data',
    lede: 'What your account keeps, and what you can do about it.', icon: <LockKeyhole {...NAV_ICON} /> },
  security: { label: 'Security', heading: 'Security',
    lede: 'Your password, and where your account is signed in.', icon: <ShieldCheck {...NAV_ICON} /> },
};

// Ids of each section's heading: the panel names itself by it, and focus moves to it when the section opens.
const SECTION_HEADING: Record<SectionId, string> = {
  overview: 'acct-overview-heading', personalization: 'acct-personalization-heading', files: 'acct-files-heading',
  subscription: 'acct-billing-heading', privacy: 'acct-privacy-heading', security: 'acct-security-heading',
};

function useAccountFiles(onSessionEnded: () => void, context: number) {
  const [files, setFiles] = useState<Loadable<api.StoredFile[]>>({ state: 'loading' });
  const [storage, setStorage] = useState<Loadable<api.StorageSummary>>({ state: 'loading' });
  // The latest callback, without making the load depend on its identity: the list is asked for once when
  // the dashboard opens, and again only when the customer presses Try again.
  const ended = useRef(onSessionEnded);
  ended.current = onSessionEnded;
  const load = useCallback(async (): Promise<boolean> => {
    setFiles({ state: 'loading' });
    const result = await accountCall((account) => api.listFiles(account));   // See the overview's reads.
    if (!result) return false;
    if (result.ok) setFiles({ state: 'ready', value: result.data });
    else if (result.status === 401) { ended.current(); return false; }
    else setFiles({ state: 'error' });
    return true;
  }, []);
  // The space the file store counts for the account (Phase 4C.3): shown only as the server states it. Without it the
  // page shows no total at all, never the sum of the listed sizes (which leaves out what the store still counts).
  const loadStorage = useCallback(async () => {
    setStorage({ state: 'loading' });
    const result = await accountCall((account) => api.getStorage(account));
    if (!result) return;
    if (result.ok) setStorage({ state: 'ready', value: result.data });
    else if (result.status === 401) ended.current();
    else if (result.status === 404 || result.status === 403) setStorage({ state: 'unavailable' });
    else setStorage({ state: 'error' });
  }, []);
  // The space follows the list (see the overview's reads: at most four at once).
  useEffect(() => {
    if (FILES_OFFERED) void load().then((current) => { if (current) void loadStorage(); });
  }, [load, loadStorage, context]);
  return { files, setFiles, load, storage, loadStorage };
}

/* A Premium membership's state, from the billing status Stripe reported (never assumed). */
const SUBSCRIPTION_STATES: Record<string, { label: string; tone: StatusTone }> = {
  active: { label: 'Active', tone: 'good' }, trialing: { label: 'Trial period', tone: 'good' },
  past_due: { label: 'Payment overdue', tone: 'warn' }, unpaid: { label: 'Unpaid', tone: 'warn' },
  incomplete: { label: 'Awaiting payment', tone: 'warn' }, paused: { label: 'Paused', tone: 'muted' },
  canceled: { label: 'Ended', tone: 'muted' }, incomplete_expired: { label: 'Checkout expired', tone: 'muted' },
};

type Membership = {
  state: { label: string; tone: StatusTone } | null;
  /* One line for the overview: "Renews December 1, 2026" or "Premium until November 30, 2026". */
  line: string | null;
  periodEnd: string | null;
  daysLeft: number | null;
  /* Automatic renewal (an active subscription not set to end), a scheduled end (renewal turned off), or neither. */
  renews: boolean;
  ending: boolean;
};

function membershipOf(tier: api.Entitlements['tier'] | null, billing: Loadable<api.BillingStatus>): Membership {
  const none: Membership = { state: null, line: null, periodEnd: null, daysLeft: null, renews: false, ending: false };
  if (tier !== 'paid' || billing.state !== 'ready') return none;
  const status = billing.value.subscription_status;
  const periodEnd = formatDate(billing.value.current_period_end, true);
  const daysLeft = daysUntil(billing.value.current_period_end);
  const ending = billing.value.cancel_at_period_end;
  const known = status ? SUBSCRIPTION_STATES[status] ?? null : null;
  const renews = status === 'active' && !ending && periodEnd !== null;
  return {
    state: ending && (status === 'active' || status === 'trialing') ? { label: 'Set to end', tone: 'info' } : known,
    line: !periodEnd ? null : ending ? `Premium until ${periodEnd}` : renews ? `Renews ${periodEnd}` : null,
    periodEnd, daysLeft, renews, ending: ending && periodEnd !== null,
  };
}

function Dashboard({ user, context, plan, billing, security, usage, onRetryPlan, onRetryBilling, onRetryUsage, onRetrySecurity,
                     onSessionEnded, checkoutReturn, onRefreshPlan, onNameSaved, preferences, onPreferencesSaved,
                     verificationRefused, onVerificationRefused, verificationRequest }: {
  user: api.AccountUser; context: number; plan: Loadable<api.Entitlements>; billing: Loadable<api.BillingStatus>;
  security: Loadable<api.AccountSecurity>; usage: Loadable<api.DailyAllowance | 'not-enforced' | null>;
  onRetryPlan: () => void; onRetryBilling: () => void; onRetryUsage: () => void; onRetrySecurity: () => void;
  onSessionEnded: () => void;
  verificationRefused: boolean; onVerificationRefused: (user: api.AccountUser, context: number) => void;
  verificationRequest: ReturnType<typeof useVerificationRequest>;
  checkoutReturn: CheckoutReturn; onRefreshPlan: () => void; onNameSaved: (name: string) => void;
  preferences: api.AccountPreferences | null; onPreferencesSaved: (saved: api.AccountPreferences) => void;
}) {
  const [location, navigate] = useLocation();
  const { returnTarget } = useCustomerSession();
  const facts = usePlanFacts(true);
  const appearance = useAppearance();

  /* --- which section is shown: the address decides ------------------------------------------------------------ */
  const securityOffers = security.state === 'ready' ? security.value : null;
  const deletionOffered = !!securityOffers?.deletion_request;
  // Privacy & data gathers what the account can manage about its information: file retention (a files deployment)
  // and the deletion request (where the server offers it). With neither, there is nothing to show and no section.
  const privacyOffered = FILES_OFFERED || deletionOffered;
  const privacyUndecided = !FILES_OFFERED && security.state === 'loading';
  const requested = sectionAt(location) ?? 'overview';
  const offered = (id: SectionId) => id === 'files' ? FILES_OFFERED : id === 'privacy' ? privacyOffered || privacyUndecided : true;
  const section: SectionId = offered(requested) ? requested : 'overview';
  useEffect(() => {
    // An address for a section this deployment or account does not have: the overview, at its own address.
    if (requested !== section) navigate(SECTION_PATHS.overview, { replace: true });
  }, [requested, section, navigate]);
  const nav: SectionId[] = (['overview', 'personalization', 'files', 'subscription', 'privacy', 'security'] as SectionId[])
    .filter((id) => id === 'files' ? FILES_OFFERED : id === 'privacy' ? privacyOffered || section === 'privacy' : true);

  const headings = useRef<Partial<Record<SectionId, HTMLHeadingElement | null>>>({});
  const navList = useRef<HTMLUListElement>(null);
  const shownSection = useRef<SectionId>(section);
  useEffect(() => {
    // On a phone the navigation is a row that scrolls sideways: keep the current section in view within it (only
    // sideways: the page itself does not move).
    const list = navList.current;
    const current = list?.querySelector<HTMLElement>('[aria-current="page"]');
    if (list && current && list.scrollWidth > list.clientWidth) {
      const left = current.offsetLeft - list.offsetLeft;
      if (left < list.scrollLeft || left + current.offsetWidth > list.scrollLeft + list.clientWidth) {
        list.scrollLeft = Math.max(0, left - 16);
      }
    }
    if (shownSection.current === section) return;
    shownSection.current = section;
    // The section changed (a link, Back or Forward): reading continues at its heading. Never while the account is
    // being confirmed (focus then rests on the status line).
    if (!accountCheckPending()) headings.current[section]?.focus({ preventScroll: true });
  }, [section]);
  // Choosing the section already shown adds no history entry: focus simply moves to its heading.
  const choose = (id: SectionId) => (event: ReactMouseEvent<HTMLAnchorElement>) => {
    if (id !== section) return;
    event.preventDefault();
    headings.current[id]?.focus({ preventScroll: true });
  };
  const head = (id: SectionId, extra?: ReactNode) => (
    <div className={id === 'overview' ? 'sr-only' : 'dash-section-head'}>
      <h2 id={SECTION_HEADING[id]} className="dash-section-title" tabIndex={-1}
          ref={(element) => { headings.current[id] = element; }}>{SECTIONS[id].heading}</h2>
      {SECTIONS[id].lede && <p className="dash-section-lede">{SECTIONS[id].lede}</p>}
      {extra}
    </div>
  );
  const panel = (id: SectionId) => ({
    id: `acct-panel-${id}`, 'aria-labelledby': SECTION_HEADING[id], hidden: section !== id,
    className: `dash-panel dash-panel-${id}`, 'data-testid': `account-panel-${id}`,
  });

  /* --- the profile dialog, opened from the overview or from Personalization ------------------------------------ */
  const [editingProfile, setEditingProfile] = useState(false);
  const profileOpener = useRef<HTMLElement | null>(null);
  const [profileNotice, setProfileNotice] = useState<{ where: 'overview' | 'personalization'; notice: NoticeData } | null>(null);
  const profileFrom = useRef<'overview' | 'personalization'>('overview');
  const [profileNoticeRef, focusProfileNotice] = useFocusOn<HTMLDivElement>();
  const closeProfile = () => setEditingProfile(false);
  // Once the dialog has closed (the page behind a modal dialog cannot take focus), focus returns to the button that
  // opened it, unless a save just put its notice there to read.
  const profileWasOpen = useRef(false);
  useEffect(() => {
    if (editingProfile) { profileWasOpen.current = true; return; }
    if (!profileWasOpen.current) return;
    profileWasOpen.current = false;
    if (!profileNotice) profileOpener.current?.focus();
  }, [editingProfile, profileNotice]);
  const openProfile = (from: 'overview' | 'personalization') => (event: ReactMouseEvent<HTMLButtonElement>) => {
    if (accountCheckPending()) return;
    profileOpener.current = event.currentTarget;
    profileFrom.current = from;
    setProfileNotice(null);
    setEditingProfile(true);
  };
  const profileSaved = (name: string) => {
    onNameSaved(name);
    setEditingProfile(false);
    setProfileNotice({ where: profileFrom.current, notice: { tone: 'success', title: 'Profile updated',
      body: <>Kalillac will greet you as <bdi>{name}</bdi>.</> } });
    focusProfileNotice();
  };

  /* --- account actions on the overview and in Security ------------------------------------------------------------ */
  const stored = useAccountFiles(onSessionEnded, context);
  const memberSince = formatDate(user.created_at, false);
  // The verification email request is kept by the account page (useVerificationRequest): one at a time for this
  // account, shared by the overview and Plan & billing, and still known after this dashboard is replaced. Its answer is
  // shown where it was asked for (the overview's callout, or Plan & billing beside the upgrade it unlocks), and only
  // for the account it was sent for.
  const verify = verificationRequest;
  const verificationAnswer = verify.answer && verify.answer.account === user.id ? verify.answer : null;
  const verification = verificationAnswer?.notice ?? null;
  const verificationFrom = verificationAnswer?.from ?? 'overview';
  // A checkout refused for an unverified address is kept by the account page (useVerificationRefusal), which outlives
  // this dashboard; while it stands, the whole dashboard shows the address as not verified.
  const emailVerified = verificationRefused ? false : user.email_verified;
  const [verificationRef, focusVerification] = useFocusOn<HTMLDivElement>();
  const [signOutNotice, setSignOutNotice] = useState<NoticeData | null>(null);
  const [signOutRef, focusSignOut] = useFocusOn<HTMLDivElement>();
  const signOut = usePendingGuard();
  const tier = plan.state === 'ready' ? plan.value.tier : null;
  const membership = membershipOf(tier, billing);

  const requestVerification = (from: VerificationFrom = 'overview') => void verify.request(from);
  // A new answer takes focus, as before; one already shown before this dashboard was rebuilt doesn't take it again.
  const focusedAnswer = useRef(verificationAnswer?.focus ?? 0);
  useEffect(() => {
    const focus = verificationAnswer?.focus ?? 0;
    if (focus && focus !== focusedAnswer.current) focusVerification();
    focusedAnswer.current = focus;
  }, [verificationAnswer?.focus, focusVerification]);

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

  const fileCount = stored.files.state === 'ready' ? stored.files.value.length : null;
  const storage = stored.storage.state === 'ready' ? stored.storage.value : null;
  const securityItems = ['Sign out', securityOffers?.sessions ? 'signed-in sessions' : null,
    securityOffers?.password_change ? 'password' : null].filter((item): item is string => item !== null);
  const premiumLimit = facts?.daily.premium ?? null;
  const initial = initialOf(user.display_name, user.email);

  const planBadge = plan.state === 'ready' ? (plan.value.tier === 'paid'
      ? <><Crown size={16} strokeWidth={2.2} className="acct-premium-mark" aria-hidden="true" /><span>Kalillac Premium</span></> : 'Free account')
    : plan.state === 'loading' ? <span className="acct-quiet-inline">Loading…</span>
      : <span className="acct-inline-problem">Couldn’t load your plan. <button type="button" className="acct-text-button" onClick={onRetryPlan}>Try again</button></span>;

  return (
    <div className="dash" data-testid="account-dashboard" data-section={section}>
      <nav className="dash-nav" aria-label="Account sections">
        <ul className="dash-tabs" ref={navList}>
          {nav.map((id) => (
            <li key={id}>
              <Link href={SECTION_PATHS[id]} id={`acct-tab-${id}`} className="dash-tab" onClick={choose(id)}
                    aria-current={section === id ? 'page' : undefined} data-testid={`account-tab-${id}`}>
                <span className="dash-tab-icon">{SECTIONS[id].icon}</span>
                <span className="dash-tab-label">{SECTIONS[id].label}</span>
                {id === 'files' && fileCount !== null && fileCount > 0 && (
                  <span className="dash-tab-count"><span aria-hidden="true">{fileCount.toLocaleString('en-US')}</span><span className="sr-only">, {count(fileCount, 'file', 'files')}</span></span>
                )}
              </Link>
            </li>
          ))}
        </ul>
        <a className="dash-nav-chat" href={chatHref(returnTarget)} data-testid="link-dashboard-chat">
          <MessageSquareText size={17} strokeWidth={1.9} aria-hidden="true" />Back to chat
        </a>
      </nav>

      <div className="dash-panels">
        {/* --- Overview ------------------------------------------------------------------------------------------ */}
        <section {...panel('overview')}>
          {head('overview')}
          {returnTarget && (
            <a className="acct-return" href={chatHref(returnTarget)} data-testid="link-return-to-space">
              <ArrowLeft size={16} strokeWidth={2} aria-hidden="true" />
              {returnTarget.conversation ? 'Back to your Space and conversation' : 'Back to your Space'}
            </a>
          )}
          <section className="acct-identity dash-hero" aria-labelledby="acct-details-heading" data-tier={tier ?? undefined}
                   data-testid="account-identity">
            <h3 id="acct-details-heading" className="sr-only">Account details</h3>
            <div className="dash-hero-who">
              {initial && <span className="dash-avatar" aria-hidden="true">{initial}</span>}
              <div className="acct-identity-main">
                <p className="acct-greeting" data-testid="account-greeting">
                  {user.display_name
                    ? <>Hey there, <bdi data-testid="account-display-name">{user.display_name}</bdi>!</>
                    : 'Welcome to your Kalillac account'}
                </p>
                <p className="acct-identity-email" data-testid="account-email">{breakableEmail(user.email)}</p>
                <p className="acct-identity-meta">
                  {memberSince && <span>Member since <span data-testid="account-member-since">{memberSince}</span></span>}
                  {emailVerified === true && (
                    <span className="dash-hero-verified" data-testid="account-verification">
                      <Check size={14} strokeWidth={2.4} aria-hidden="true" />Email verified
                    </span>
                  )}
                </p>
              </div>
            </div>
            <div className="dash-hero-side">
              <p className="acct-plan" data-testid="account-plan">{planBadge}</p>
              <button type="button" className="acct-button acct-button-secondary acct-button-compact acct-profile-button"
                      aria-haspopup="dialog" onClick={openProfile('overview')} data-testid="button-update-profile">
                Update your profile
              </button>
            </div>
          </section>
          {profileNotice?.where === 'overview' && <Notice notice={profileNotice.notice} focusRef={profileNoticeRef} />}

          {emailVerified === false && (
            <section className="acct-section dash-attention" aria-labelledby="acct-verification-heading">
              <div className="dash-attention-copy">
                <CircleAlert size={20} strokeWidth={2} className="dash-attention-icon" aria-hidden="true" />
                <div>
                  <h3 id="acct-verification-heading" className="acct-section-title">Verify your email address</h3>
                  <p className="acct-section-text">Verification confirms you receive email at your account address, and is needed before you upgrade.</p>
                </div>
              </div>
              <div className="acct-section-value" data-testid="account-verification">
                <div className="acct-row-detail">
                  <span className="acct-unverified">Not verified yet</span>
                  <button type="button" className="acct-button acct-button-secondary acct-button-compact"
                          aria-disabled={verify.pending || undefined} onClick={() => requestVerification('overview')}
                          data-testid="button-request-verification">
                    {verify.pending && <Spinner />}{verify.pending ? 'Requesting…' : 'Send verification email'}
                  </button>
                </div>
              </div>
              {verification && verificationFrom === 'overview' && <Notice notice={verification} focusRef={verificationRef} />}
            </section>
          )}
          {emailVerified === true && verification && verificationFrom === 'overview' && <Notice notice={verification} focusRef={verificationRef} />}

          <ul className="dash-cards" aria-label="Your account at a glance" data-files={FILES_OFFERED || undefined}>
            <li className="dash-card dash-card-usage" data-testid="summary-usage">
              <UsageSummary usage={usage} onRetry={onRetryUsage} tier={tier} premiumLimit={premiumLimit} />
            </li>
            <li className="dash-card dash-card-plan" data-testid="summary-subscription" data-tier={tier ?? undefined}>
              <div className="dash-card-head">
                <span className="dash-card-icon"><CreditCard {...CARD_ICON} /></span>
                <h3 className="dash-card-label">Plan & billing</h3>
              </div>
              <p className="dash-card-value">{tier === 'paid' ? 'Kalillac Premium' : tier === 'free' ? 'Free' : '…'}</p>
              <p className="dash-card-meta">
                {tier === 'paid'
                  ? (membership.state ? <><Status tone={membership.state.tone}>{membership.state.label}</Status>{membership.line && <span data-testid="summary-membership">{membership.line}</span>}</>
                    : 'Your membership and billing.')
                  : tier === 'free' ? 'Compare plans, and upgrade when you’re ready.' : 'Your plan and billing.'}
              </p>
              <Link href={SECTION_PATHS.subscription} className="dash-card-link" data-testid="summary-open-subscription">
                {tier === 'free' ? 'See plans and upgrade' : 'Manage plan & billing'}<ArrowRight size={15} strokeWidth={2} aria-hidden="true" />
              </Link>
            </li>
            {FILES_OFFERED && (
              <li className="dash-card" data-testid="summary-files">
                <div className="dash-card-head">
                  <span className="dash-card-icon"><FolderOpen {...CARD_ICON} /></span>
                  <h3 className="dash-card-label">My Files</h3>
                </div>
                <p className="dash-card-value">
                  {fileCount === null ? '…' : fileCount === 0 ? 'No files' : count(fileCount, 'file', 'files')}
                </p>
                {storage && storage.canAdd === false ? (
                  /* This account may not add files (the server's can_add): no space is offered to it, so none is shown
                     as available. What it already has can still be downloaded and deleted in My Files. */
                  <p className="dash-card-meta" data-testid="summary-files-cannot-add">
                    {fileCount ? `${fileSize(storage.usedBytes)} stored. ` : ''}
                    {facts?.files?.tier === 'paid' ? 'Adding files is part of Kalillac Premium.' : 'Adding files isn’t available to this account right now.'}
                  </p>
                ) : storage && storage.limitBytes > 0 ? (
                  <div className="dash-card-meter">
                    <Meter label="Storage" max={storage.limitBytes} used={storage.usedBytes} reserved={storage.reservedBytes}
                           tone={storageTone(storage)}
                           valueText={`${fileSize(storage.usedBytes)} of ${fileSize(storage.limitBytes)} used`} />
                    <p className="dash-card-meta">{fileSize(storage.usedBytes)} of {fileSize(storage.limitBytes)} used</p>
                  </div>
                ) : (
                  <p className="dash-card-meta">
                    {fileCount ? (storage ? `${fileSize(storage.usedBytes)} stored.` : 'Download or delete them in My Files.')
                      : 'Files you attach and documents Kalillac creates are kept here.'}
                  </p>
                )}
                {(stored.storage.state === 'error' || stored.storage.state === 'unavailable') && (
                  <p className="dash-card-note" data-testid="summary-storage-unavailable">Storage totals aren’t available right now.</p>
                )}
                <Link href={SECTION_PATHS.files} className="dash-card-link" data-testid="summary-open-files">
                  Open My Files<ArrowRight size={15} strokeWidth={2} aria-hidden="true" />
                </Link>
              </li>
            )}
            <li className="dash-card" data-testid="summary-personalization">
              <div className="dash-card-head">
                <span className="dash-card-icon"><UserRound {...CARD_ICON} /></span>
                <h3 className="dash-card-label">Personalization</h3>
              </div>
              <p className="dash-card-value">{user.display_name ? <bdi>{user.display_name}</bdi> : 'No display name yet'}</p>
              <p className="dash-card-meta" data-testid="summary-personalization-meta">
                {preferences ? `${LENGTH_COPY[preferences.responseLength].label} responses. ` : ''}{APPEARANCE_NAMES[appearance]} appearance in this browser.
              </p>
              <Link href={SECTION_PATHS.personalization} className="dash-card-link" data-testid="summary-open-personalization">
                Personalize<ArrowRight size={15} strokeWidth={2} aria-hidden="true" />
              </Link>
            </li>
            <li className="dash-card" data-testid="summary-security">
              <div className="dash-card-head">
                <span className="dash-card-icon"><ShieldCheck {...CARD_ICON} /></span>
                <h3 className="dash-card-label">Security</h3>
              </div>
              <p className="dash-card-value">Your sign-in</p>
              <p className="dash-card-meta" data-testid="summary-security-meta">{security.state === 'loading'
                ? 'Sign out of this browser. Your other security settings are loading…'
                : security.state === 'error' ? 'Sign out of this browser. Your other security settings couldn’t be loaded.'
                : securityItems.length > 1
                  ? `${securityItems.slice(0, -1).join(', ')} and ${securityItems[securityItems.length - 1]}.` : 'Sign out of this browser.'}</p>
              <Link href={SECTION_PATHS.security} className="dash-card-link" data-testid="summary-open-security">
                Open Security<ArrowRight size={15} strokeWidth={2} aria-hidden="true" />
              </Link>
            </li>
          </ul>

          {tier === 'free' && billing.state === 'ready' && <PremiumDiscovery context={context} />}
        </section>

        {/* --- Personalization --------------------------------------------------------------------------------- */}
        <section {...panel('personalization')}>
          {head('personalization')}
          {profileNotice?.where === 'personalization' && <Notice notice={profileNotice.notice} focusRef={profileNoticeRef} />}
          <div className="dash-group" role="group" aria-labelledby="acct-group-account" data-testid="preferences-account">
          <div className="dash-group-head">
            <p className="dash-group-title" id="acct-group-account">Saved to your account</p>
            <p className="dash-group-text">These follow you to every device and browser you sign in to.</p>
          </div>
          <section className="acct-section acct-setting" aria-labelledby="acct-name-heading" data-testid="name-section">
            <div className="acct-setting-head">
              <h3 id="acct-name-heading" className="acct-section-title">Display name <span className="dash-optional">Optional</span></h3>
              <p className="acct-section-text">Kalillac uses it to greet you. It isn’t public and isn’t used to sign in.</p>
            </div>
            <div className="acct-setting-body">
              <div className="dash-value-row">
                <p className="dash-value" data-testid="personalization-display-name">
                  {user.display_name ? <bdi>{user.display_name}</bdi> : <span className="acct-quiet-inline">No display name yet</span>}
                </p>
                <button type="button" className="acct-button acct-button-secondary acct-button-compact" aria-haspopup="dialog"
                        onClick={openProfile('personalization')} data-testid="button-edit-display-name">
                  {user.display_name ? 'Change display name' : 'Add a display name'}
                </button>
              </div>
            </div>
          </section>
          {preferences && (
            <PreferencesSection preferences={preferences} shown={section === 'personalization'} context={context}
                                onSaved={onPreferencesSaved} onSessionEnded={onSessionEnded} />
          )}
          </div>
          <div className="dash-group" role="group" aria-labelledby="acct-group-browser" data-testid="preferences-browser">
          <div className="dash-group-head">
            <p className="dash-group-title" id="acct-group-browser">This browser only</p>
            <p className="dash-group-text">Kept on this device, not in your account. Another browser can look different.</p>
          </div>
          <section className="acct-section acct-setting dash-appearance" aria-labelledby="acct-appearance-heading" data-testid="appearance-section">
            <div className="acct-setting-head dash-appearance-head">
              <h3 id="acct-appearance-heading" className="acct-section-title">Appearance</h3>
              <p className="acct-section-text">Choose how Kalillac looks in this browser. The choice is kept in this browser only.</p>
            </div>
            <div className="acct-setting-body">
              <AppearanceControl variant="cards" labelledBy="acct-appearance-heading" />
            </div>
          </section>
          </div>
        </section>
        <ProfileDialog open={editingProfile} current={user.display_name} onClose={closeProfile} opener={profileOpener}
                       onSaved={profileSaved} onSessionEnded={onSessionEnded} />

        {/* --- My Files ---------------------------------------------------------------------------------------- */}
        {FILES_OFFERED && (
          <section {...panel('files')}>
            {head('files')}
            <FilesSection files={stored.files} setFiles={stored.setFiles} load={stored.load} storage={stored.storage}
                          loadStorage={stored.loadStorage} keptDays={facts?.files?.keptDays ?? null}
                          premiumFiles={facts?.files?.tier === 'paid'}
                          onSessionEnded={onSessionEnded} />
          </section>
        )}

        {/* --- Plan & billing ---------------------------------------------------------------------------------- */}
        <section {...panel('subscription')}>
          {head('subscription')}
          <MembershipCard tier={tier} membership={membership} billing={billing} usage={usage}>
            {billing.state === 'loading' && <Pending label="Loading your plan and billing…" />}
            {billing.state === 'error' && (
              <Problem onRetry={onRetryBilling} testid="billing-error">Billing details couldn’t be loaded.</Problem>
            )}
            {billing.state === 'unavailable' && (
              <section className="acct-section dash-membership-billing" aria-labelledby="acct-plan-heading" data-testid="plan-section">
                <h3 id="acct-plan-heading" className="sr-only">Your plan</h3>
                <p className="acct-section-text">
                  {tier === 'paid' ? 'This account has Kalillac Premium.' : tier === 'free' ? 'This account is on the Free plan.' : 'Your plan couldn’t be loaded.'}
                  {' '}Billing isn’t available here right now.
                </p>
              </section>
            )}
            {billing.state === 'ready' && plan.state === 'ready' && (
              <BillingSection status={billing.value} tier={plan.value.tier} emailVerified={emailVerified} membership={membership}
                              onSessionEnded={onSessionEnded} checkoutReturn={checkoutReturn} onRefreshPlan={onRefreshPlan}
                              verification={{ request: () => requestVerification('billing'), pending: verify.pending,
                                notice: verificationFrom === 'billing' ? verification : null, noticeRef: verificationRef }}
                              onVerificationRequired={() => onVerificationRefused(user, context)} />
            )}
            {billing.state === 'ready' && plan.state !== 'ready' && (
              <Problem onRetry={onRetryPlan} testid="plan-error">Your plan couldn’t be loaded.</Problem>
            )}
          </MembershipCard>
          {tier === 'free' && (
            <p className="dash-compare">
              <Link href={ACCOUNT_PATHS.premium} className="acct-link" data-testid="link-compare-plans">Compare Free and Premium</Link>
            </p>
          )}
        </section>

        {/* --- Privacy & data ---------------------------------------------------------------------------------- */}
        {(privacyOffered || section === 'privacy') && (
          <section {...panel('privacy')}>
            {head('privacy')}
            <section className="acct-section acct-setting" aria-labelledby="acct-kept-heading" data-testid="privacy-kept">
              <div className="acct-setting-head">
                <h3 id="acct-kept-heading" className="acct-section-title">What your account keeps</h3>
                <p className="acct-section-text">Temporary chats aren’t saved to your account.{FILES_OFFERED ? ' A file from a temporary chat is, as listed here.' : ''}</p>
              </div>
              <div className="acct-setting-body">
                <ul className="dash-kept">
                  <li>Your sign-in email, display name and preferences</li>
                  <li>Your plan and its billing status (payments are handled by Stripe)</li>
                  {FILES_OFFERED && <li>Files you attach and documents Kalillac creates{facts?.files ? `, for ${count(facts.files.keptDays, 'day', 'days')} each` : ''}</li>}
                  <li>Conversations you keep in My Spaces</li>
                </ul>
              </div>
            </section>
            {FILES_OFFERED && (
              <section className="acct-section acct-setting" aria-labelledby="acct-retention-heading" data-testid="privacy-files">
                <div className="acct-setting-head">
                  <h3 id="acct-retention-heading" className="acct-section-title">Your files</h3>
                  <p className="acct-section-text">
                    {facts?.files ? `Each file stays available for ${count(facts.files.keptDays, 'day', 'days')} after it’s stored. `
                      : 'Each file shows how long it stays available. '}
                    You can delete any of them sooner.
                  </p>
                </div>
                <div className="acct-setting-body">
                  <div className="acct-actions">
                    <Link href={SECTION_PATHS.files} className="acct-button acct-button-secondary" data-testid="link-manage-files">Manage your files</Link>
                  </div>
                </div>
              </section>
            )}
            <section className="acct-section acct-setting" aria-labelledby="acct-browser-heading" data-testid="privacy-browser">
              <div className="acct-setting-head">
                <h3 id="acct-browser-heading" className="acct-section-title">This browser</h3>
                <p className="acct-section-text">
                  A Light or Dark appearance is kept in this browser only, not in your account. Choosing System removes it.
                </p>
              </div>
              <div className="acct-setting-body">
                <div className="acct-actions">
                  <Link href={SECTION_PATHS.personalization} className="acct-button acct-button-secondary" data-testid="link-privacy-appearance">Change appearance</Link>
                </div>
              </div>
            </section>
            {/* The deletion request appears only once the server has offered it; until then, or when it can't be read
                or isn't offered, this says so (and a failed read can be tried again). */}
            <CapabilityState security={security} offered={deletionOffered} onRetry={onRetrySecurity} where="privacy" context={context} />
            {deletionOffered && <DeletionSection paid={tier === 'paid'} membership={membership} onSessionEnded={onSessionEnded} />}
          </section>
        )}

        {/* --- Security ---------------------------------------------------------------------------------------- */}
        <section {...panel('security')}>
          {head('security')}
          <section className="acct-section acct-setting" aria-labelledby="acct-session-heading">
            <div className="acct-setting-head">
              <h3 id="acct-session-heading" className="acct-section-title">This browser</h3>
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
          <CapabilityState security={security} offered={!!(securityOffers?.sessions || securityOffers?.password_change)}
                           onRetry={onRetrySecurity} where="security" context={context} />
          {securityOffers?.sessions && <SessionsSection onSessionEnded={onSessionEnded} />}
          {securityOffers?.password_change && <PasswordSection onSessionEnded={onSessionEnded} />}
        </section>

      </div>
    </div>
  );
}

const APPEARANCE_NAMES: Record<Appearance, string> = { light: 'Light', dark: 'Dark', system: 'System' };

/* --- preferences (Phase 4C.3): the default reasoning mode and the response length --------------------------------------
   Account-wide, kept by the server (PUT /api/account/preferences) and read with the account itself (GET /me), so they
   follow the customer to every signed-in device. A choice is shown at once and saved after a short pause, so moving
   through the cards with the arrow keys saves once; a refused or failed save puts the stored value back and says why.
   The reasoning modes offered are the chat's own answer for this account (GET /api/chat/reasoning-modes, read when
   Personalization is first opened for an account context): a mode the account may not use is shown with its reason and
   cannot be chosen, and the server refuses it too. Neither preference is a limit: the chat still checks every request,
   and the customer's own message decides what a reply needs. */

const MODE_COPY: Record<api.ReasoningMode, { label: string; hint: string }> = {
  quick: { label: 'Quick', hint: 'Prioritizes speed for straightforward questions and everyday tasks.' },
  balanced: { label: 'Balanced', hint: 'A practical balance between response speed and reasoning effort.' },
  deep: { label: 'Deep', hint: 'Additional reasoning effort for demanding, multi-step work.' },
};

const LENGTH_COPY: Record<api.ResponseLength, { label: string; hint: string }> = {
  concise: { label: 'Concise', hint: 'Brief, direct answers without extra background.' },
  standard: { label: 'Standard', hint: 'Kalillac’s usual length and level of detail.' },
  detailed: { label: 'Detailed', hint: 'Thorough explanations with context and examples.' },
};

const PREFERENCE_PROBLEMS: Record<string, string> = {
  reasoning_mode_not_allowed: 'That reasoning mode isn’t part of your current plan.',
  reasoning_modes_unavailable: 'Reasoning options aren’t available right now.',
};

const SAVE_PAUSE_MS = 500;
type PreferenceChanges = { reasoningMode?: api.ReasoningMode | null; responseLength?: api.ResponseLength };

function PreferencesSection({ preferences, shown, context, onSaved, onSessionEnded }: {
  preferences: api.AccountPreferences; shown: boolean; context: number;
  onSaved: (saved: api.AccountPreferences) => void; onSessionEnded: () => void;
}) {
  /* What the chat lets this account use, asked once per account context, when the section is first shown. */
  const [offer, setOffer] = useState<Loadable<api.ReasoningOffer | null>>({ state: 'loading' });
  const offeredFor = useRef(-1);
  const ended = useRef(onSessionEnded);
  ended.current = onSessionEnded;
  const loadOffer = useCallback(async () => {
    offeredFor.current = context;
    setOffer({ state: 'loading' });
    const result = await accountCall((account) => api.getReasoningModes(account));
    if (!result) { offeredFor.current = -1; return; }          // Superseded: asked again for the new context.
    if (result.ok) setOffer({ state: 'ready', value: result.data });
    else if (result.status === 401) ended.current();
    else setOffer({ state: 'error' });
  }, [context]);
  useEffect(() => { if (shown && offeredFor.current !== context) void loadOffer(); }, [shown, context, loadOffer]);

  /* Choices shown at once; one save after a short pause; a later choice made while one is saving is saved next. */
  const [pending, setPending] = useState<PreferenceChanges>({});
  const [status, setStatus] = useState<{ mode: string; length: string }>({ mode: '', length: '' });
  const [problem, setProblem] = useState<{ field: 'mode' | 'length'; notice: NoticeData } | null>(null);
  const queued = useRef<PreferenceChanges>({});
  const timer = useRef<number | null>(null);
  const saving = useRef(false);
  useEffect(() => {
    // A new account context: nothing chosen for the previous one is shown or saved.
    queued.current = {};
    if (timer.current !== null) window.clearTimeout(timer.current);
    timer.current = null;
    setPending({});
    setStatus({ mode: '', length: '' });
    setProblem(null);
  }, [context]);
  useEffect(() => () => { if (timer.current !== null) window.clearTimeout(timer.current); }, []);

  const flush = useCallback(async () => {
    if (saving.current) return;
    const changes = queued.current;
    queued.current = {};
    const keys = Object.keys(changes) as (keyof PreferenceChanges)[];
    if (!keys.length) return;
    const fields = { mode: 'reasoningMode' in changes, length: 'responseLength' in changes };
    saving.current = true;
    setStatus((now) => ({ mode: fields.mode ? 'Saving…' : now.mode, length: fields.length ? 'Saving…' : now.length }));
    const result = await accountCall((account) => api.updatePreferences(changes, account));
    saving.current = false;
    const settled = (current: PreferenceChanges) => {
      const next = { ...current };
      for (const key of keys) if (!(key in queued.current)) delete next[key];
      return next;
    };
    if (!result) { setPending(settled); setStatus({ mode: '', length: '' }); return; }
    if (result.ok) {
      onSaved(result.data);
      setPending(settled);
      setStatus((now) => ({ mode: fields.mode ? 'Saved.' : now.mode, length: fields.length ? 'Saved.' : now.length }));
    } else if (result.status === 401) {
      ended.current();
      return;
    } else {
      setPending(settled);                     // The stored value is shown again.
      setStatus((now) => ({ mode: fields.mode ? '' : now.mode, length: fields.length ? '' : now.length }));
      const text = (result.code && PREFERENCE_PROBLEMS[result.code])
        || (result.status === 429 ? waitPhrase(result.retryAfter) : 'Check your connection, then try again.');
      setProblem({ field: fields.mode ? 'mode' : 'length',
                   notice: { tone: 'error', title: 'Your preference couldn’t be saved', body: text } });
    }
    if (Object.keys(queued.current).length) void flush();
  }, [onSaved]);

  const choose = (changes: PreferenceChanges) => {
    if (accountCheckPending()) return;
    setProblem(null);
    setPending((now) => ({ ...now, ...changes }));
    queued.current = { ...queued.current, ...changes };
    setStatus((now) => ({ mode: 'reasoningMode' in changes ? '' : now.mode,
                          length: 'responseLength' in changes ? '' : now.length }));
    if (timer.current !== null) window.clearTimeout(timer.current);
    timer.current = window.setTimeout(() => { timer.current = null; void flush(); }, SAVE_PAUSE_MS);
  };

  const mode = 'reasoningMode' in pending ? pending.reasoningMode ?? null : preferences.reasoningMode;
  const length = pending.responseLength ?? preferences.responseLength;
  const ready = offer.state === 'ready' ? offer.value : null;
  const offered = ready ? api.REASONING_MODES.filter((m) => ready.allowed.includes(m) || ready.premium.includes(m)) : [];
  const lapsed = ready && preferences.reasoningMode !== null && !ready.allowed.includes(preferences.reasoningMode)
    ? preferences.reasoningMode : null;
  const modeChoices: Choice<api.ReasoningMode | null>[] = ready ? [
    { value: null, label: 'Kalillac’s default', hint: `${MODE_COPY[ready.defaultMode].label}, the mode Kalillac uses unless you choose another.`,
      icon: <Sparkles size={17} strokeWidth={1.9} /> },
    ...offered.map((m) => ({ value: m, label: MODE_COPY[m].label, hint: MODE_COPY[m].hint,
      tag: ready.allowed.includes(m) ? undefined : 'Premium', disabled: !ready.allowed.includes(m),
      icon: m === 'quick' ? <Zap size={17} strokeWidth={1.9} /> : m === 'balanced' ? <Scale size={17} strokeWidth={1.9} />
        : <Layers size={17} strokeWidth={1.9} /> })),
  ] : [];
  const lengthChoices: Choice<api.ResponseLength>[] = api.RESPONSE_LENGTHS.map((value) => ({
    value, label: LENGTH_COPY[value].label, hint: LENGTH_COPY[value].hint,
    icon: value === 'concise' ? <AlignLeft size={17} strokeWidth={1.9} /> : value === 'standard'
      ? <AlignJustify size={17} strokeWidth={1.9} /> : <ListTree size={17} strokeWidth={1.9} />,
  }));

  return (
    <>
      {(offer.state !== 'ready' || ready !== null) && (
        <section className="acct-section acct-setting dash-preference" aria-labelledby="acct-mode-heading" data-testid="reasoning-preference">
          <div className="acct-setting-head">
            <h3 id="acct-mode-heading" className="acct-section-title">Default reasoning</h3>
            <p className="acct-section-text" id="acct-mode-text">New conversations in the chat start with this mode, on every device you sign in to. You can choose another mode for any message.</p>
          </div>
          <div className="acct-setting-body">
            {offer.state === 'loading' && <Pending label="Loading reasoning options…" />}
            {offer.state === 'error' && (
              <Problem onRetry={() => void loadOffer()} testid="reasoning-options-error">Reasoning options couldn’t be loaded.</Problem>
            )}
            {ready && (
              <>
                {lapsed && (
                  <div data-testid="reasoning-preference-lapsed">
                    <Notice notice={{ tone: 'caution', title: `${MODE_COPY[lapsed].label} isn’t available on your current plan`,
                      body: `New conversations start with ${MODE_COPY[ready.defaultMode].label} instead. Your choice is kept for when it’s available again, or you can choose another.` }} />
                  </div>
                )}
                <ChoiceCards choices={modeChoices} chosen={lapsed && mode === lapsed ? null : mode}
                             onChoose={(value) => choose({ reasoningMode: value })} labelledBy="acct-mode-heading"
                             describedBy="acct-mode-text" testid="choice-reasoning" />
              </>
            )}
            <p className="dash-pref-status" role="status" data-testid="reasoning-preference-status">{status.mode}</p>
            {problem?.field === 'mode' && <Notice notice={problem.notice} />}
          </div>
        </section>
      )}
      <section className="acct-section acct-setting dash-preference" aria-labelledby="acct-length-heading" data-testid="length-preference">
        <div className="acct-setting-head">
          <h3 id="acct-length-heading" className="acct-section-title">Response length</h3>
          <p className="acct-section-text" id="acct-length-text">A general preference for answers in the chat and in My Spaces, not a limit. Kalillac still follows what you ask in a message, and gives complete code and steps when a request needs them. Files Kalillac creates, and its short note about each, aren’t affected.</p>
        </div>
        <div className="acct-setting-body">
          <ChoiceCards choices={lengthChoices} chosen={length} onChoose={(value) => choose({ responseLength: value })}
                       labelledBy="acct-length-heading" describedBy="acct-length-text" testid="choice-length" />
          <p className="dash-pref-status" role="status" data-testid="length-preference-status">{status.length}</p>
          {problem?.field === 'length' && <Notice notice={problem.notice} />}
        </div>
      </section>
    </>
  );
}


function storageTone(storage: api.StorageSummary): MeterTone {
  if (storage.remainingBytes === 0 || (storage.filesLimit > 0 && storage.filesRemaining === 0)) return 'out';
  return storage.limitBytes > 0 && storage.remainingBytes / storage.limitBytes <= 0.1 ? 'low' : 'normal';
}

/* --- today's responses (the overview's first card) ------------------------------------------------------------------
   The server's own figures for the account's daily allowance: what it has charged today, what requests still in progress
   are holding, what is left, and when a new allowance begins (in the customer's own time zone). Nothing is computed from
   them but the bar's proportions. Without them the card says so plainly, and claims no figure. */
function UsageSummary({ usage, onRetry, tier, premiumLimit }: {
  usage: Loadable<api.DailyAllowance | 'not-enforced' | null>; onRetry: () => void; tier: api.Entitlements['tier'] | null;
  premiumLimit: number | null;
}) {
  const header = (
    <div className="dash-card-head">
      <span className="dash-card-icon"><MessageSquareText {...CARD_ICON} /></span>
      <h3 className="dash-card-label" id="acct-usage-heading">Today’s responses</h3>
    </div>
  );
  if (usage.state === 'loading') {
    return <>{header}<div className="dash-usage-skeleton" aria-hidden="true"><i /><i /><i /></div>
      <p className="sr-only" role="status">Loading today’s responses…</p></>;
  }
  if (usage.state === 'error') {
    return <>{header}<Problem onRetry={onRetry} testid="usage-error" retryTestid="button-retry-usage">Today’s responses couldn’t be loaded.</Problem></>;
  }
  if (usage.state === 'ready' && usage.value === 'not-enforced') {
    return <>{header}<p className="dash-card-value">No daily limit</p>
      <p className="dash-card-meta" data-testid="usage-not-enforced">No daily response limit applies to your account right now.</p></>;
  }
  if (usage.state === 'unavailable' || usage.value === null) {
    return <>{header}<p className="dash-card-meta" data-testid="usage-unavailable">Details of your daily responses aren’t available here yet.</p></>;
  }
  const allowance = usage.value;
  if (allowance === 'not-enforced') return null;                    // Handled above; narrows the type.
  const { limit, used, reserved, remaining, resetsAt } = allowance;
  const reset = resetPhrase(resetsAt);
  const tone: MeterTone = remaining === 0 ? 'out' : remaining / limit <= 0.2 ? 'low' : 'normal';
  const upgrade = tier === 'free' && premiumLimit !== null && premiumLimit > limit;
  const valueText = `${used.toLocaleString('en-US')} of ${limit.toLocaleString('en-US')} responses used today`
    + (reserved ? `, ${reserved.toLocaleString('en-US')} in progress` : '') + `, ${remaining.toLocaleString('en-US')} left`;
  return (
    <div className="dash-usage" data-tone={tone} data-testid="usage-ready">
      {header}
      <p className="dash-usage-figure">
        <strong data-testid="usage-remaining">{remaining.toLocaleString('en-US')}</strong>
        <span>{remaining === 1 ? 'response' : 'responses'} left today</span>
      </p>
      <p className="dash-meter-caption" aria-hidden="true" data-testid="usage-meter-caption">
        <span>Daily allowance</span><span>{(used + reserved).toLocaleString('en-US')} of {limit.toLocaleString('en-US')} counted</span>
      </p>
      <Meter label="Today’s responses" max={limit} used={used} reserved={reserved} tone={tone} valueText={valueText}
             testid="usage-meter" />
      <ul className="dash-usage-legend" data-testid="usage-legend">
        <li><i className="dash-dot dash-dot-used" aria-hidden="true" />{used.toLocaleString('en-US')} used</li>
        {reserved > 0 && <li><i className="dash-dot dash-dot-reserved" aria-hidden="true" />{reserved.toLocaleString('en-US')} in progress</li>}
        <li><i className="dash-dot dash-dot-limit" aria-hidden="true" />{limit.toLocaleString('en-US')} a day</li>
      </ul>
      {reset && <p className="dash-usage-reset" data-testid="usage-reset"><Clock3 size={15} strokeWidth={2} aria-hidden="true" />Resets {reset}</p>}
      {reserved > 0 && (
        <p className="dash-usage-note" data-testid="usage-reserved">
          {reserved === 1 ? 'A request in progress is' : `${reserved.toLocaleString('en-US')} requests in progress are`} temporarily holding part of today’s allowance.
        </p>
      )}
      {remaining === 0 && (
        <p className="dash-usage-note dash-usage-out" data-testid="usage-out">
          You’ve used today’s responses.{reset ? ` More are available ${reset}.` : ''}
          {upgrade && <> Kalillac Premium includes {premiumLimit!.toLocaleString('en-US')} a day. <Link href={ACCOUNT_PATHS.premium} className="acct-link">Explore Kalillac Premium</Link></>}
        </p>
      )}
    </div>
  );
}

/* --- Plan & billing: the membership card --------------------------------------------------------------------------
   Premium: the membership as Stripe reports it (its state, the current period and how much paid access is left), with
   the billing actions. Free: the plan and its daily responses as the server states them, and the way to upgrade.
   Nothing here states a price: none is configured in the application, and Stripe's checkout shows it. */
function MembershipCard({ tier, membership, billing, usage, children }: {
  tier: api.Entitlements['tier'] | null; membership: Membership; billing: Loadable<api.BillingStatus>;
  usage: Loadable<api.DailyAllowance | 'not-enforced' | null>; children: ReactNode;
}) {
  const allowance = usage.state === 'ready' && usage.value !== 'not-enforced' ? usage.value : null;
  const facts: [string, ReactNode, string][] = [];
  /* Three different situations, never blurred: automatic renewal (the next renewal date), a cancellation (renewal off:
     when Premium ends and how long is left), and anything else Stripe reports (when the current period ends). */
  if (tier === 'paid' && membership.state) facts.push(['Status', <Status tone={membership.state.tone}>{membership.state.label}</Status>, 'status']);
  if (tier === 'paid' && membership.periodEnd) {
    facts.push([membership.ending ? 'Premium ends' : membership.renews ? 'Next renewal' : 'Current period ends',
      membership.periodEnd, 'period-end']);
    facts.push(['Renewal', membership.renews ? 'Automatic' : membership.ending ? 'Off, won’t renew' : 'Not scheduled', 'renewal']);
  }
  if (tier === 'paid' && membership.ending && membership.daysLeft !== null) {
    facts.push(['Premium left', count(membership.daysLeft, 'day', 'days'), 'days-left']);
  }
  if (allowance) facts.push(['Daily responses', `${allowance.limit.toLocaleString('en-US')} a day`, 'daily']);
  void billing;
  return (
    <article className="dash-membership" data-tier={tier ?? undefined} data-testid="membership-card" aria-labelledby="acct-membership-heading">
      <div className="dash-membership-top">
        <span className="dash-membership-mark" aria-hidden="true">{tier === 'paid' ? <Crown size={22} strokeWidth={2} /> : <Sparkles size={21} strokeWidth={1.9} />}</span>
        <div>
          <p className="dash-membership-kicker">Your plan</p>
          <h3 className="dash-membership-name" id="acct-membership-heading">{tier === 'paid' ? 'Kalillac Premium' : tier === 'free' ? 'Free' : 'Your plan'}</h3>
        </div>
      </div>
      {facts.length > 0 && (
        <dl className="dash-membership-facts" data-testid="membership-facts">
          {facts.map(([term, value, key]) => (
            <div key={key} data-testid={`membership-${key}`}><dt>{term}</dt><dd>{value}</dd></div>
          ))}
        </dl>
      )}
      <div className="dash-membership-body">{children}</div>
    </article>
  );
}

/* --- Kalillac Premium, for a Free account ------------------------------------------------------------------------
   What Premium adds here, as practical benefits, and nothing this deployment does not offer (account-api
   getPremiumCapabilities). No amount is stated (this page is not told one) and there is no urgency: Explore
   Kalillac Premium opens the Premium page (/account/premium), which sets out the plans and leads to the upgrade
   in Plan & billing, where Stripe's checkout (which shows the cost before any payment) starts. */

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
      <h3 id="acct-premium-heading" className="acct-section-title acct-premium-title">
        <Crown size={16} strokeWidth={2.2} className="acct-premium-mark" aria-hidden="true" /><span>What Kalillac Premium adds</span>
      </h3>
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
   delete any of them, whatever the plan (Codex F6). Nothing here uploads or makes a file. The list is searched,
   filtered and ordered in the page only (at most a few hundred records); nothing about it is sent anywhere. */

const FILES_OFFERED = document.documentElement.getAttribute('data-kalillac-files') === 'on';

const FILE_ICON = { size: 16, strokeWidth: 2, 'aria-hidden': true } as const;
const SORTS = Object.keys(SORT_LABELS) as FileSort[];

/* The stored-file space as the file store counts it, or a plain statement that it can't be shown. */
function StorageSummaryPanel({ storage, onRetry, fileCount, premiumFiles }: {
  storage: Loadable<api.StorageSummary>; onRetry: () => void; fileCount: number | null; premiumFiles: boolean;
}) {
  if (storage.state === 'loading') {
    return <div className="dash-storage" data-testid="storage-summary" aria-busy="true"><p className="acct-quiet-inline">Loading your storage…</p></div>;
  }
  if (storage.state !== 'ready') {
    return (
      <div className="dash-storage dash-storage-quiet" data-testid="storage-summary">
        <div className="dash-storage-unknown">
          <HardDrive {...FILE_ICON} />
          <p data-testid="storage-unavailable">Your storage totals aren’t available right now.</p>
          {storage.state === 'error' && (
            <button type="button" className="acct-button acct-button-secondary acct-button-compact dash-retry" onClick={onRetry}
                    data-testid="button-retry-storage"><RefreshCw size={15} strokeWidth={2} aria-hidden="true" />Try again</button>
          )}
        </div>
        <p className="dash-storage-note">Your files are listed below as usual. How much space they use is shown here once it can be read.</p>
      </div>
    );
  }
  const s = storage.value;
  /* An account that may not add files (the server's can_add false: a Free account where files need Premium, or a
     former Premium account) is offered no space: its stored total is shown, never a quota or space "available"
     (2026-12-05). Its files stay listed below, to download while available and to delete. */
  const locked = s.canAdd === false;
  const tone = locked ? 'normal' : storageTone(s);
  const files = !locked && s.filesLimit > 0 ? `${s.filesUsed.toLocaleString('en-US')} of ${s.filesLimit.toLocaleString('en-US')} files` : count(s.filesUsed, 'file', 'files');
  return (
    <div className="dash-storage" data-tone={tone} data-testid="storage-summary">
      <div className="dash-storage-head">
        <span className="dash-card-icon"><HardDrive {...CARD_ICON} /></span>
        <div className="dash-storage-figures">
          <p className="dash-storage-used" data-testid="storage-used">
            {locked && s.usedBytes === 0 && s.filesUsed === 0 ? <strong>No files stored</strong> : <>
              <strong>{fileSize(s.usedBytes)}</strong>
              {!locked && s.limitBytes > 0 ? <span> of {fileSize(s.limitBytes)} used</span> : <span> stored</span>}
            </>}
          </p>
          {!(locked && s.filesUsed === 0) && (
            <p className="dash-storage-meta">{files}{!locked && s.limitBytes > 0 && <> · {fileSize(s.remainingBytes)} available</>}</p>
          )}
        </div>
      </div>
      {!locked && s.limitBytes > 0 && (
        <Meter label="Storage" max={s.limitBytes} used={s.usedBytes} reserved={s.reservedBytes} tone={tone}
               valueText={`${fileSize(s.usedBytes)} of ${fileSize(s.limitBytes)} used, ${fileSize(s.remainingBytes)} available`}
               testid="storage-meter" />
      )}
      {fileCount !== null && s.filesUsed !== fileCount && (
        <p className="dash-storage-note" data-testid="storage-count-difference">
          Your storage counts {count(s.filesUsed, 'file', 'files')} and this list shows {fileCount.toLocaleString('en-US')}.
          {' '}The storage total includes every item held for your account, including any that can’t be shown in the list,
          and the two can differ for a moment while a file is being added or deleted.
        </p>
      )}
      {(s.reservedBytes > 0 || s.filesReserved > 0) && (
        <p className="dash-storage-note" data-testid="storage-reserved">An upload in progress is holding {fileSize(s.reservedBytes)} until it finishes.</p>
      )}
      {!locked && s.expiredBytes !== null && s.expiredFiles !== null && s.expiredFiles > 0 && (
        <p className="dash-storage-note" data-testid="storage-expired">
          This includes {fileSize(s.expiredBytes)} in {count(s.expiredFiles, 'expired file', 'expired files')}, which still
          {s.expiredFiles === 1 ? ' counts' : ' count'} until {s.expiredFiles === 1 ? 'it’s' : 'they’re'} cleared away. Deleting {s.expiredFiles === 1 ? 'it' : 'them'} frees the space now.
        </p>
      )}
      {locked && (
        <div className="dash-storage-locked">
          <p className="dash-storage-note" data-testid="storage-cannot-add">
            {premiumFiles ? 'Adding new files is part of Kalillac Premium.' : 'Adding new files isn’t available to this account right now.'}
            {' '}{(fileCount ?? s.filesUsed) > 0 ? 'You can still download and delete the files you have.' : ''}
          </p>
          {premiumFiles && (
            <Link href={ACCOUNT_PATHS.premium} className="acct-link" data-testid="link-storage-premium">Explore Kalillac Premium</Link>
          )}
        </div>
      )}
      {tone === 'out' && <p className="dash-storage-note dash-storage-out" data-testid="storage-full">Your storage is full. Delete files you no longer need to make room.</p>}
    </div>
  );
}

function FilesSection({ files, setFiles, load, storage, loadStorage, keptDays, premiumFiles, onSessionEnded }: {
  files: Loadable<api.StoredFile[]>;
  setFiles: (update: (current: Loadable<api.StoredFile[]>) => Loadable<api.StoredFile[]>) => void;
  load: () => Promise<boolean>; storage: Loadable<api.StorageSummary>; loadStorage: () => Promise<void>;
  keptDays: number | null; premiumFiles: boolean; onSessionEnded: () => void;
}) {
  // The file whose deletion is being confirmed. Choosing Delete only opens the dialog; nothing is deleted
  // until Delete file is pressed there.
  const [target, setTarget] = useState<api.StoredFile | null>(null);
  const [open, setOpen] = useState(false);
  const [problem, setProblem] = useState<NoticeData | null>(null);
  const [notice, setNotice] = useState<NoticeData | null>(null);
  const [noticeRef, focusNotice] = useFocusOn<HTMLDivElement>();
  const remove = usePendingGuard();

  /* Search, filters and order. The controls are uncontrolled (as every field on these pages): what they hold is read
     from them on each change, and a reset writes them back. */
  const searchRef = useRef<HTMLInputElement>(null);
  const sortRef = useRef<HTMLSelectElement>(null);
  const groupRef = useRef<HTMLSelectElement>(null);
  const stateRef = useRef<HTMLSelectElement>(null);
  const originRef = useRef<HTMLSelectElement>(null);
  const [arrangement, setArrangement] = useState<Arrangement>(DEFAULT_ARRANGEMENT);
  const readControls = useCallback(() => {
    const pick = <T extends string>(value: string | undefined, allowed: readonly T[], fallback: T): T =>
      allowed.includes(value as T) ? value as T : fallback;
    setArrangement({
      query: (searchRef.current?.value ?? '').slice(0, 255),
      sort: pick(sortRef.current?.value, SORTS, 'newest'),
      group: pick(groupRef.current?.value, ['all', ...Object.keys(FILE_GROUP_LABELS)] as (FileGroup | 'all')[], 'all'),
      state: pick(stateRef.current?.value, ['all', 'available', 'expired'] as FileState[], 'all'),
      origin: pick(originRef.current?.value, ['all', 'uploaded', 'generated'] as FileOrigin[], 'all'),
    });
  }, []);
  const resetControls = () => {
    if (searchRef.current) searchRef.current.value = '';
    for (const select of [groupRef, stateRef, originRef]) if (select.current) select.current.value = 'all';
    readControls();
    searchRef.current?.focus();
  };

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
      void loadStorage();                        // The store's own totals, after the deletion.
    } else if (result.status === 401) { setOpen(false); onSessionEnded(); }
    else setProblem(result.status === 0 ? UNREACHABLE : SECURITY_UNAVAILABLE);
  });

  const all = files.state === 'ready' ? files.value : [];
  const total = all.length;
  const groups = groupsPresent(all);
  const shown = arrangeFiles(all, arrangement);
  const activeFilters = [arrangement.group !== 'all', arrangement.state !== 'all', arrangement.origin !== 'all'].filter(Boolean).length;
  const filtered = arrangement.query.trim() !== '' || activeFilters > 0;
  // On a phone the sort and filter controls fold behind one button (search stays in view); they open by themselves
  // while a filter is on, so an active filter is never hidden.
  const [toolsOpen, setToolsOpen] = useState(false);
  const hasExpired = all.some((file) => !file.available);
  const hasOrigins = new Set(all.map((file) => file.origin).filter(Boolean)).size > 1;
  // A filter whose choice no longer exists (its last file was deleted) falls back to all, as the control shows.
  useEffect(() => { if (files.state === 'ready') readControls(); }, [files, readControls]);
  const resultText = !filtered ? count(total, 'file', 'files')
    : `Showing ${shown.length.toLocaleString('en-US')} of ${count(total, 'file', 'files')}`;
  const filterText = activeFilters === 0 ? null : activeFilters === 1 ? '1 filter on' : `${activeFilters} filters on`;

  return (
    <section className="acct-section acct-files-section" aria-labelledby="acct-files-heading" data-testid="files-section">
      <StorageSummaryPanel storage={storage} onRetry={() => void loadStorage()} fileCount={files.state === 'ready' ? total : null}
                           premiumFiles={premiumFiles} />
      {keptDays !== null && !(storage.state === 'ready' && storage.value.canAdd === false && files.state === 'ready' && total === 0) && (
        <p className="dash-files-retention"><CalendarClock {...FILE_ICON} />Each file stays available for {count(keptDays, 'day', 'days')} after it’s stored.</p>
      )}
      {notice && <Notice notice={notice} focusRef={noticeRef} />}
      {files.state === 'loading' && <Pending label="Loading your files…" />}
      {files.state === 'error' && (
        <Problem onRetry={() => void load()} testid="files-error">Your files couldn’t be loaded.</Problem>
      )}
      {files.state === 'ready' && total === 0 && (
        <div className="acct-empty" data-testid="files-empty">
          <span className="acct-empty-mark" aria-hidden="true"><FolderOpen size={21} strokeWidth={1.9} /></span>
          <p className="acct-empty-title">No files yet</p>
          {/* An account that may not add files (the server's can_add) is not invited to attach any. */}
          {storage.state === 'ready' && storage.value.canAdd === false ? (
            <p className="acct-empty-text" data-testid="files-empty-cannot-add">
              {premiumFiles ? 'Attaching files to a message and having Kalillac create documents are part of Kalillac Premium.'
                : 'Adding files isn’t available to this account right now.'}
            </p>
          ) : (
            <p className="acct-empty-text">Files you attach to a message and documents Kalillac creates for you appear here.</p>
          )}
        </div>
      )}
      {files.state === 'ready' && total > 0 && (
        <>
          <div className="dash-files-tools" role="search" aria-label="Search and filter your files" data-testid="files-tools"
               data-open={toolsOpen || activeFilters > 0 || undefined}>
            <div className="dash-search" data-active={arrangement.query.trim() !== '' || undefined}>
              <label htmlFor="files-search" className="sr-only">Search files by name</label>
              <Search size={17} strokeWidth={2} className="dash-search-icon" aria-hidden="true" />
              <input id="files-search" ref={searchRef} type="search" placeholder="Search by file name" autoComplete="off"
                     spellCheck={false} maxLength={255} onInput={readControls} data-testid="input-search-files" />
            </div>
            <button type="button" className="acct-button acct-button-secondary acct-button-compact dash-files-toggle"
                    aria-expanded={toolsOpen || activeFilters > 0} aria-controls="files-filters" disabled={activeFilters > 0}
                    onClick={() => setToolsOpen((open) => !open)} data-testid="button-files-filters">
              <SlidersHorizontal size={16} strokeWidth={2} aria-hidden="true" />
              {filterText ? `Sort and filter (${filterText})` : 'Sort and filter'}
            </button>
            <div className="dash-files-filters" id="files-filters">
            <div className="dash-select">
              <label htmlFor="files-sort">Sort</label>
              <select id="files-sort" ref={sortRef} onChange={readControls} data-testid="select-sort-files">
                {SORTS.map((sort) => <option key={sort} value={sort}>{SORT_LABELS[sort]}</option>)}
              </select>
            </div>
            <div className="dash-select" data-active={arrangement.group !== 'all' || undefined}>
              <label htmlFor="files-type">Type</label>
              <select id="files-type" ref={groupRef} onChange={readControls} data-testid="select-type-files">
                <option value="all">All types</option>
                {groups.map(([group, n]) => <option key={group} value={group}>{FILE_GROUP_LABELS[group]} ({n})</option>)}
              </select>
            </div>
            {hasExpired && (
              <div className="dash-select" data-active={arrangement.state !== 'all' || undefined}>
                <label htmlFor="files-state">Show</label>
                <select id="files-state" ref={stateRef} onChange={readControls} data-testid="select-state-files">
                  <option value="all">All files</option>
                  <option value="available">Available to download</option>
                  <option value="expired">Expired</option>
                </select>
              </div>
            )}
            {hasOrigins && (
              <div className="dash-select" data-active={arrangement.origin !== 'all' || undefined}>
                <label htmlFor="files-origin">Source</label>
                <select id="files-origin" ref={originRef} onChange={readControls} data-testid="select-origin-files">
                  <option value="all">Any source</option>
                  <option value="generated">Created by Kalillac</option>
                  <option value="uploaded">Attached by you</option>
                </select>
              </div>
            )}
            </div>
          </div>
          <div className="dash-files-count-row">
            <p className="dash-files-count" role="status" data-testid="files-count">
              {resultText}{filterText && <span className="dash-files-filtered" data-testid="files-filter-state"> · {filterText}</span>}
            </p>
            {filtered && (
              <button type="button" className="acct-text-button dash-files-clear" onClick={resetControls} data-testid="button-clear-file-filters">
                <X size={15} strokeWidth={2} aria-hidden="true" />Clear search and filters
              </button>
            )}
          </div>
          {shown.length === 0 ? (
            <div className="acct-empty" data-testid="files-no-results">
              <span className="acct-empty-mark" aria-hidden="true"><SearchX size={21} strokeWidth={1.9} /></span>
              <p className="acct-empty-title">{arrangement.query.trim() ? 'No files match your search' : 'No files match these filters'}</p>
              <p className="acct-empty-text">Try another name, or clear the search and filters to see all {count(total, 'file', 'files')}.</p>
              <button type="button" className="acct-button acct-button-secondary acct-button-compact" onClick={resetControls}
                      data-testid="button-clear-file-filters-empty">
                <X size={15} strokeWidth={2} aria-hidden="true" />Clear search and filters
              </button>
            </div>
          ) : (
            <ul className="acct-files" data-testid="files-list">
              {shown.map((file) => <FileRow key={file.id} file={file} onDelete={() => ask(file)} />)}
            </ul>
          )}
        </>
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

function FileRow({ file, onDelete }: { file: api.StoredFile; onDelete: () => void }) {
  const until = formatDate(file.expires_at, true);
  const left = file.available ? daysUntil(file.expires_at) : null;
  const added = day(file.created_at, 'short');
  const download = file.available ? api.fileDownloadPath(file.id) : null;
  const kind = fileKind(file.filename);
  return (
    <li className="acct-file" data-testid="file-row" data-available={file.available}>
      <span className={`file-badge file-badge-${kind.tone}`} aria-hidden="true">{kind.badge}</span>
      <div className="acct-file-main">
        <span className="acct-file-name" title={file.filename}>{file.filename}</span>
        <span className="acct-file-meta">
          <span>{kind.label}</span><span>{fileSize(file.size)}</span>
          <span className={file.available ? undefined : 'acct-file-expired'}>
            {file.available ? (until ? `Available until ${until}` : 'Available') : 'Expired, no longer downloadable'}
          </span>
        </span>
        {(added || file.origin || (left !== null && left <= 3)) && (
          <span className="acct-file-meta acct-file-meta-second">
            {file.origin && <span>{file.origin === 'generated' ? 'Created by Kalillac' : 'Attached by you'}</span>}
            {added && <span>Added {added}</span>}
            {left !== null && left <= 3 && <span><Status tone="warn">{left === 1 ? 'Last day to download' : `${left} days left to download`}</Status></span>}
          </span>
        )}
      </div>
      <div className="acct-file-actions">
        {download && (
          <a className="acct-button acct-button-secondary acct-button-compact" href={download}
             download={file.filename} aria-label={`Download ${file.filename}`} data-testid="link-download-file">
            <Download {...FILE_ICON} />Download
          </a>
        )}
        <button type="button" className="acct-button acct-button-danger-quiet acct-button-compact"
                onClick={onDelete} aria-haspopup="dialog"
                aria-label={`Delete ${file.filename}`} data-testid="button-delete-file">
          <Trash2 {...FILE_ICON} />Delete
        </button>
      </div>
    </li>
  );
}

/* --- account security: sessions, password, deletion request --------------------------------------------------- */

const SECURITY_UNAVAILABLE: NoticeData = {
  tone: 'error', title: 'That couldn’t be completed right now', body: 'Try again in a few minutes.',
};

/* The deletion request's refusal while billing can still charge (409 billing_resolution_required): nothing changed and
   this browser stays signed in. */
const BILLING_BLOCKS_DELETION: NoticeData = {
  tone: 'error', title: 'This account can’t be deleted yet',
  body: 'Its billing can still charge, for example while Kalillac Premium is set to renew. Cancel Premium in Plan & billing; once it’s set to end, request deletion again. You’re still signed in.',
};

/* What stands where security actions would be while they are not shown (2026-12-05). The actions themselves appear only
   once the server has offered them (GET /api/account/security); this never shows one. Loading: a status line. A failed
   read: what failed, and Try again (the same read). Not offered here (404/403, or the server offers none of them): a
   plain explanation, with nothing to retry. */
function CapabilityState({ security, offered, onRetry, where, context }: {
  security: Loadable<api.AccountSecurity>; offered: boolean; onRetry: () => void; where: 'security' | 'privacy'; context: number;
}) {
  const what = where === 'security' ? 'Your password and session settings' : 'Account deletion settings';
  /* Try again (2026-12-05 corrections): the button leaves with the failure it belongs to. A retry asked for from the
     focused Try again owns focus: while the read is under way focus rests on the section's heading, and it stays there
     when the read succeeds (whatever the server then offers follows it in reading order; nothing is offered before its
     answer); should the read fail again, it moves to the new Try again. The retry gives focus up for good the moment
     focus leaves that heading, wherever it goes (a key press, a click, another section, the account being confirmed),
     and when the account context changes; it never takes focus back. */
  const retrying = useRef(false);                 // A retry's answer is awaited.
  const ownsFocus = useRef(false);                // Focus is still where that retry put it.
  const releaseOwnership = useRef<(() => void) | null>(null);
  const retryRef = useRef<HTMLButtonElement | null>(null);
  const giveUpFocus = () => { ownsFocus.current = false; releaseOwnership.current?.(); releaseOwnership.current = null; };
  useEffect(() => { retrying.current = false; giveUpFocus(); }, [context]);
  useEffect(() => giveUpFocus, []);
  useEffect(() => {
    if (!retrying.current) return;
    const heading = document.getElementById(SECTION_HEADING[where]);
    const panel = heading?.closest<HTMLElement>('.dash-panel');
    const shown = !!heading && !!panel && !panel.hidden && !accountCheckPending();
    if (security.state === 'loading') {
      // The focused Try again has just left, so focus is on nothing: it goes to the heading, and is owned until it leaves.
      const active = document.activeElement;
      if (!ownsFocus.current || !heading || !shown || (active && active !== document.body)) { giveUpFocus(); return; }
      heading.focus();
      const left = () => { if (document.activeElement !== heading) giveUpFocus(); };   // Not when the window loses focus.
      heading.addEventListener('blur', left);
      releaseOwnership.current = () => heading.removeEventListener('blur', left);
      return;
    }
    retrying.current = false;
    const owned = ownsFocus.current && shown && document.activeElement === heading;
    giveUpFocus();
    if (owned && security.state === 'error') retryRef.current?.focus();
  }, [security.state, where]);
  const retry = () => {
    giveUpFocus();
    retrying.current = true;
    ownsFocus.current = !!retryRef.current && document.activeElement === retryRef.current;
    onRetry();
  };
  if (security.state === 'loading') {
    return (
      <div className="dash-capability" data-testid={`${where}-capability-loading`}>
        <Pending label={where === 'security' ? 'Loading your password and session settings…' : 'Loading your account settings…'} />
      </div>
    );
  }
  if (security.state === 'error') {
    return (
      <div className="dash-capability">
        <Problem onRetry={retry} testid={`${where}-capability-error`} retryTestid={`button-retry-${where}-capability`} retryRef={retryRef}>
          {what} couldn’t be loaded. They aren’t shown until they can be checked.
        </Problem>
      </div>
    );
  }
  if (offered) return null;
  return (
    <section className="acct-section acct-setting dash-capability-unavailable" aria-labelledby={`acct-${where}-unavailable-heading`}
             data-testid={`${where}-capability-unavailable`}>
      <div className="acct-setting-head">
        <h3 id={`acct-${where}-unavailable-heading`} className="acct-section-title">
          {where === 'security' ? 'Password and sessions' : 'Account deletion'}
        </h3>
      </div>
      <div className="acct-setting-body">
        <p className="acct-section-text">
          {where === 'security'
            ? 'Changing your password and signing out other sessions aren’t available here right now.'
            : 'Requesting account deletion isn’t available here right now.'}
        </p>
      </div>
    </section>
  );
}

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

  /* Sign out everywhere ends this session too, so it is confirmed first (2026-12-05): the button only opens the dialog,
     and the request is sent only from its confirming button. Cancel, Escape or a click outside send nothing; focus goes
     back to the button. A failure is shown in the dialog, which stays open to try again or cancel. */
  const [confirming, setConfirming] = useState(false);
  const [confirmProblem, setConfirmProblem] = useState<NoticeData | null>(null);
  const askEverywhere = () => {
    if (accountCheckPending()) return;
    setNotice(null); setConfirmProblem(null); setConfirming(true);
  };
  const closeConfirm = () => { setConfirming(false); setConfirmProblem(null); };

  const signOutEverywhere = () => void everywhere.run(async () => {
    setConfirmProblem(null);
    const result = await accountCall((account) => api.revokeAllSessions(account));
    if (!result) return;
    if (result.ok) {
      setConfirming(false);
      carryNotice({ tone: 'info', title: 'You’re signed out everywhere', body: 'Sign in again to continue.' });
      navigate(ACCOUNT_PATHS.signIn);
      return;
    }
    if (result.status === 401) { setConfirming(false); onSessionEnded(); return; }
    setConfirmProblem(securityProblem(result));
  });

  return (
    <section className="acct-section acct-setting" aria-labelledby="acct-sessions-heading" data-testid="sessions-section">
      <div className="acct-setting-head">
        <h3 id="acct-sessions-heading" className="acct-section-title">Signed-in sessions</h3>
        <p className="acct-section-text">Sign out every other browser and device where your account is signed in, or sign out everywhere, including here. Devices aren’t listed one by one.</p>
      </div>
      <div className="acct-setting-body">
      {notice && <Notice notice={notice} focusRef={noticeRef} />}
      <div className="acct-actions">
        <button type="button" className="acct-button acct-button-secondary" aria-disabled={others.pending || undefined}
                onClick={signOutOthers} data-testid="button-revoke-others">
          {others.pending && <Spinner />}{others.pending ? 'Signing out…' : 'Sign out other sessions'}
        </button>
        <button type="button" className="acct-button acct-button-danger" aria-haspopup="dialog"
                onClick={askEverywhere} data-testid="button-revoke-all">
          Sign out everywhere
        </button>
      </div>
      </div>
      <ConfirmDialog open={confirming} title="Sign out everywhere?" confirmLabel="Sign out everywhere" busyLabel="Signing out…"
                     pending={everywhere.pending} error={confirmProblem} testid="dialog-revoke-all"
                     cancelTestid="button-cancel-revoke-all" confirmTestid="button-confirm-revoke-all"
                     mark={<LogOut size={21} strokeWidth={1.9} />}
                     onConfirm={signOutEverywhere} onCancel={closeConfirm} onWithdraw={closeConfirm}>
        <p>Every session of your account ends, on every browser and device, including this one.</p>
        <p>You’ll need to sign in again to continue.</p>
      </ConfirmDialog>
    </section>
  );
}

const CURRENT_PASSWORD_WRONG = 'That isn’t your current password.';
const NEW_PASSWORD_LENGTH = 'Use 12–256 characters.';
const NEW_PASSWORD_UNCHANGED = 'Your new password must be different from your current password.';

type SayingPart = 'current' | 'next' | 'notice';
type FieldProblem = [problem: string | null, field: RefObject<HTMLInputElement | null>, label: string, part: SayingPart];
type Saying = { id: number; text: string };

/* Password change, corrected 2026-12-06 (Codex NEEDS CORRECTION on ebb5c9cc8b04): each field's error and aria-invalid
   (which also draws the invalid border) describe what the field holds now, not what it held at the last submission.
   - Editing the current password clears its error. Once the new password has been refused, it is checked again at
     every change (typed, pasted or autofilled), in characters as the server counts them.
   - The server's refusal of a field's value marks that field only while it still holds the value refused. An answer
     that arrives after the customer changed the field says the password wasn't changed, without taking focus from them.
   - An error newly shown is said once: by focus (the field's aria-describedby) when focus moves to its field, otherwise
     by the form's status region. Submission still validates both fields, and the server still enforces its own rules.
   Corrected again 2026-12-06 (Codex NEEDS CORRECTION on 1c5e981): focus moves to an invalid field only once its error
   and aria-invalid are in the DOM (a layout effect after the render that shows them), so the field is read with its
   error. Corrected a third time 2026-12-06 (Codex NEEDS CORRECTION on c191255): a status region is atomic, so one
   region shared by both fields re-read the unchanged field's error whenever the other changed. Each field (and the
   notice) now has its own polite status region, present and empty from the start; a field's region is emptied when its
   error resolves (a removal, which is not announced).
   Completed 2026-12-06 (owner): a new password identical to the current one is refused. Once both fields hold values,
   every change to either field checks it (the new password's error, said in its region when it appears); submission is
   refused the same way, and the server's password_unchanged answer is handled like its other refusals. */
function PasswordSection({ onSessionEnded }: { onSessionEnded: () => void }) {
  const current = useRef<HTMLInputElement>(null);
  const next = useRef<HTMLInputElement>(null);
  const [currentError, setCurrentError] = useState<string | null>(null);
  const [nextError, setNextError] = useState<string | null>(null);
  // The errors shown now, for the edit handlers (an input and a change event can both arrive for one change).
  const currentShown = useRef<string | null>(null);
  const nextShown = useRef<string | null>(null);
  const recheckNext = useRef(false);
  const [notice, setNotice] = useState<NoticeData | null>(null);
  const [noticeRef, focusNotice] = useFocusOn<HTMLDivElement>();
  // What each field's status region (and the notice's) says: a new node each time something is said, so the same words
  // said again are announced again; a node removed is not announced.
  const [said, setSaid] = useState<Partial<Record<SayingPart, Saying>>>({});
  const sayings = useRef(0);
  // The field focus is to move to once the render showing its error has been committed (see the layout effect).
  const [focusTo, setFocusTo] = useState<{ field: RefObject<HTMLInputElement | null>; request: number } | null>(null);
  const focusRequests = useRef(0);
  useLayoutEffect(() => { focusTo?.field.current?.focus(); }, [focusTo]);
  const guard = usePendingGuard();

  const say = (part: SayingPart, text: string) => {
    const id = ++sayings.current;
    setSaid(all => ({ ...all, [part]: { id, text } }));
  };
  const unsay = (part: SayingPart) => setSaid(all => {
    if (!all[part]) return all;
    const rest = { ...all };
    delete rest[part];
    return rest;
  });
  // Showing a field's error (or none) ends what the region said about the field's previous error.
  const showCurrent = (problem: string | null) => { currentShown.current = problem; setCurrentError(problem); unsay('current'); };
  const showNext = (problem: string | null) => { nextShown.current = problem; setNextError(problem); unsay('next'); };

  /* Focus goes to the first field with a problem, after its error is rendered; every problem focus does not read out
     (another field's, or the first one's when focus is already there) is said in the region. */
  const reveal = (problems: FieldProblem[]) => {
    const first = problems.find(([problem]) => problem)?.[1] ?? null;
    const moved = first !== null && document.activeElement !== first.current;
    if (first && moved) setFocusTo({ field: first, request: ++focusRequests.current });
    for (const [problem, field, label, part] of problems) {
      if (problem && !(moved && field === first)) say(part, `${label}: ${problem}`);
    }
  };

  const notChanged = (body: string) => {
    const title = 'Your password wasn’t changed';
    setNotice({ tone: 'caution', title, body });
    say('notice', `${title}. ${body}`);
  };

  // The new password's problem: the same as the current password (checked whenever both hold values), otherwise its
  // length (checked only once it has been refused, or at submission).
  const nextProblemOf = (currentValue: string, nextValue: string, lengthToo: boolean) =>
    currentValue && nextValue === currentValue ? NEW_PASSWORD_UNCHANGED
      : lengthToo ? newPasswordProblem(nextValue) : null;
  const recheckNextField = () => {
    const problem = nextProblemOf(current.current?.value ?? '', next.current?.value ?? '', recheckNext.current);
    if (problem === nextShown.current) return;
    showNext(problem);
    if (problem) say('next', `New password: ${problem}`);
  };
  const currentEdited = () => {
    if (currentShown.current) showCurrent(null);
    recheckNextField();
  };
  const nextEdited = recheckNextField;

  const submit = (event: FormEvent) => {
    event.preventDefault();
    void guard.run(async () => {
      const currentValue = current.current?.value ?? '';
      const nextValue = next.current?.value ?? '';
      const currentProblem = currentValue ? null : 'Enter your current password.';
      const nextProblem = nextProblemOf(currentValue, nextValue, true);
      showCurrent(currentProblem);
      showNext(nextProblem);
      if (nextProblem) recheckNext.current = true;
      setNotice(null);
      setSaid({});
      if (currentProblem || nextProblem) {
        reveal([[currentProblem, current, 'Current password', 'current'], [nextProblem, next, 'New password', 'next']]);
        return;
      }
      const result = await accountCall((account) => api.changePassword(currentValue, nextValue, account));
      if (!result) return;
      if (result.ok) {
        if (current.current) current.current.value = '';
        if (next.current) next.current.value = '';
        recheckNext.current = false;
        setNotice({ tone: 'success', title: 'Your password was changed',
          body: 'Every other session of this account was signed out. This browser stays signed in.' });
        focusNotice();
        return;
      }
      if (result.status === 401) { onSessionEnded(); return; }
      if (result.status === 403 && result.code === 'invalid_current_password') {
        if ((current.current?.value ?? '') !== currentValue) {
          notChanged('The current password you entered wasn’t correct. Check it, then try again.');
          return;
        }
        showCurrent(CURRENT_PASSWORD_WRONG);
        reveal([[CURRENT_PASSWORD_WRONG, current, 'Current password', 'current']]);
        return;
      }
      if (result.status === 422 && result.code === 'password_length') {
        if ((next.current?.value ?? '') !== nextValue) {
          notChanged('The new password you entered wasn’t accepted. Use 12–256 characters.');
          return;
        }
        recheckNext.current = true;
        showNext(NEW_PASSWORD_LENGTH);
        reveal([[NEW_PASSWORD_LENGTH, next, 'New password', 'next']]);
        return;
      }
      if (result.status === 422 && result.code === 'password_unchanged') {
        if ((current.current?.value ?? '') !== currentValue || (next.current?.value ?? '') !== nextValue) {
          notChanged(NEW_PASSWORD_UNCHANGED);
          return;
        }
        showNext(NEW_PASSWORD_UNCHANGED);
        reveal([[NEW_PASSWORD_UNCHANGED, next, 'New password', 'next']]);
        return;
      }
      setNotice(securityProblem(result));
      focusNotice();
    });
  };

  return (
    <section className="acct-section acct-setting" aria-labelledby="acct-password-heading" data-testid="password-section">
      <div className="acct-setting-head">
        <h3 id="acct-password-heading" className="acct-section-title">Password</h3>
        <p className="acct-section-text">Changing your password signs out every other session of this account.</p>
      </div>
      <div className="acct-setting-body">
      {notice && <Notice notice={notice} focusRef={noticeRef} />}
      <div className="sr-only" data-testid="password-announcement">
        {(['current', 'next', 'notice'] as const).map((part) => {
          const saying = said[part];
          return (
            <p key={part} role="status" aria-atomic="true" data-testid={`password-announcement-${part}`}>
              {saying ? <span key={saying.id}>{saying.text} </span> : null}
            </p>
          );
        })}
      </div>
      <form className="acct-form acct-form-inline" onSubmit={submit} noValidate aria-labelledby="acct-password-heading">
        <Field id="security-current-password" label="Current password" kind="password" autoComplete="current-password"
               inputRef={current} error={currentError} onEdit={currentEdited} />
        <Field id="security-new-password" label="New password" kind="password" autoComplete="new-password"
               inputRef={next} error={nextError} hint="12–256 characters" onEdit={nextEdited} />
        <div className="acct-actions acct-actions-form">
          <SubmitButton pending={guard.pending} idle="Change password" busy="Changing…" />
        </div>
      </form>
      </div>
    </section>
  );
}

function DeletionSection({ paid, membership, onSessionEnded }: { paid: boolean; membership: Membership; onSessionEnded: () => void }) {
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
      setNotice(result.status === 409 && result.code === 'billing_resolution_required' ? BILLING_BLOCKS_DELETION : securityProblem(result));
      focusNotice();
    });
  };

  return (
    <section className="acct-section acct-setting acct-setting-danger" aria-labelledby="acct-deletion-heading" data-testid="deletion-section">
      <div className="acct-setting-head">
        <h3 id="acct-deletion-heading" className="acct-section-title">Delete this account</h3>
        <p className="acct-section-text">
          Requesting deletion closes this account at once: it’s signed out everywhere, sign-in to it closes, and it can’t be undone. Its data isn’t erased automatically yet; the Privacy page explains how to ask for erasure.
        </p>
      </div>
      <div className="acct-setting-body">
      {notice && <Notice notice={notice} focusRef={noticeRef} />}
      {paid && <MembershipContinues membership={membership} testid="deletion-subscription-note" />}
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
          {paid && <p className="dash-deletion-confirm" data-testid="deletion-subscription-confirm">{membership.ending && membership.periodEnd
            ? 'This request doesn’t change billing, and Kalillac Premium can’t be used once this account is closed.'
            : 'This request is refused while Kalillac Premium can still charge. Cancel it first in Plan & billing.'}</p>}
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
    body: 'Checkout couldn’t start because this account’s email address isn’t verified yet. Send a verification email, then open the link in it before you upgrade.' },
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

function BillingSection({ status, tier, emailVerified, membership, onSessionEnded, checkoutReturn = null, onRefreshPlan, verification,
                          onVerificationRequired }: {
  status: api.BillingStatus; tier: api.Entitlements['tier']; emailVerified: boolean | undefined; membership: Membership;
  onSessionEnded: () => void; checkoutReturn?: CheckoutReturn; onRefreshPlan?: () => void; onVerificationRequired: () => void;
  /* The overview's own verification request (POST /api/account/email-verification/request), offered here too, beside
     the upgrade it unlocks (2026-12-05). The server still decides whether checkout may start. */
  verification?: { request: () => void; pending: boolean; notice: NoticeData | null; noticeRef: RefObject<HTMLDivElement | null> };
}) {
  const [notice, setNotice] = useState<NoticeData | null>(null);
  const returned = checkoutReturnNotice(checkoutReturn, tier);
  const awaitingConfirmation = checkoutReturn === 'success' && tier === 'free';
  const [noticeRef, focusNotice] = useFocusOn<HTMLDivElement>();
  const checkout = usePendingGuard();
  const portal = usePendingGuard();
  const periodEnd = formatDate(status.current_period_end, true);
  /* Checkout refused because this account's address isn't verified (2026-12-05 corrections). The server's answer to a
     request bound to this account outranks what the page last read: the dashboard keeps it for this account
     (onVerificationRequired) and passes the address on as not verified, so the upgrade is withdrawn (checkout is never
     tried again by itself) and the verification email is offered in its place until the server says it's verified. */
  const needsVerification = tier === 'free' && emailVerified === false;
  // Once the server says the address is verified, the refusal's notice no longer describes this account.
  useEffect(() => {
    if (emailVerified === true) setNotice((shown) => (shown === CHECKOUT_MESSAGES.email_verification_required ? null : shown));
  }, [emailVerified]);
  const paymentProblem = status.subscription_status === 'past_due' || status.subscription_status === 'unpaid';
  const verifyShown = tier === 'free' && !awaitingConfirmation && needsVerification;
  const refusalShownInVerify = verifyShown && notice === CHECKOUT_MESSAGES.email_verification_required;

  const go = (guard: ReturnType<typeof usePendingGuard>, start: (account: string) => Promise<api.ApiResult<string>>) =>
    () => void guard.run(async () => {
      setNotice(null);
      // Never started while the account is being confirmed, only for the account shown, and a Stripe page opened
      // for an account is never followed once that account stopped being established (accountCall).
      const result = await accountCall(start);
      if (!result) return;
      if (result.ok) { window.location.assign(result.data); return; }
      if (result.status === 401) { onSessionEnded(); return; }
      if (result.code === 'email_verification_required') onVerificationRequired();
      setNotice((result.code && CHECKOUT_MESSAGES[result.code]) || UNREACHABLE);
      focusNotice();
    });

  return (
    <section className="acct-section dash-membership-billing" aria-label="Billing" data-testid="billing-section">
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
      {tier === 'paid' && periodEnd && (membership.ending || membership.renews) && (
        <p className="acct-section-text" data-testid="billing-period">
          {membership.ending
            ? <>Renewal is off. Kalillac Premium stays available until {periodEnd}; after that, this account uses the Free plan.</>
            : <>Your membership renews automatically at the end of each billing period. To cancel it or update how you pay, use Manage billing.</>}
        </p>
      )}
      {paymentProblem && status.portal_available && (
        <p className="acct-section-text dash-billing-problem" data-testid="billing-payment-problem">Stripe couldn’t collect the last payment. Update your payment method in Manage billing.</p>
      )}
      {tier === 'free' && !awaitingConfirmation && (needsVerification
        ? (
          <div className="dash-billing-verify">
            {refusalShownInVerify && notice
              ? <Notice notice={notice} focusRef={noticeRef} />
              : <p className="acct-section-text" data-testid="billing-needs-verification">Verify your email address before starting a paid plan.</p>}
            {verification && (
              <>
                {verification.notice && <Notice notice={verification.notice} focusRef={verification.noticeRef} />}
                <div className="acct-actions">
                  <button type="button" className="acct-button acct-button-secondary" aria-disabled={verification.pending || undefined}
                          onClick={verification.request} data-testid="button-billing-request-verification">
                    {verification.pending && <Spinner />}{verification.pending ? 'Requesting…' : 'Send verification email'}
                  </button>
                </div>
              </>
            )}
          </div>
        )
        : <p className="acct-section-text" data-testid="billing-upgrade-note">Upgrading opens Stripe’s secure checkout, where you can review what Kalillac Premium costs before you pay. Paid access is added after Stripe confirms the payment, which can take a few minutes.</p>)}
      {notice && !refusalShownInVerify && <Notice notice={notice} focusRef={noticeRef} />}
      {/* Just back from a paid Checkout: no second purchase is offered while Stripe confirms the first. */}
      {(status.portal_available || (tier === 'free' && !needsVerification && !awaitingConfirmation)) && (
        <div className="acct-actions">
          {tier === 'free' && !needsVerification && !awaitingConfirmation && (
            <button type="button" className="acct-button acct-button-primary acct-button-upgrade" aria-disabled={checkout.pending || undefined}
                    onClick={go(checkout, api.startCheckout)} data-testid="button-upgrade">
              {checkout.pending ? <Spinner /> : <Sparkles size={18} strokeWidth={2} aria-hidden="true" />}{checkout.pending ? 'Opening checkout…' : 'Upgrade to Kalillac Premium'}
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
  // Every dashboard section is one page, kept mounted while the customer moves between sections (account-routes.ts
  // SECTION_PATHS; /account/billing, once named as Stripe's return address, is Plan & billing).
  if (sectionAt(location)) return <AccountOverviewPage />;
  switch (location) {
    case ACCOUNT_PATHS.signIn: return <SignInPage />;
    case ACCOUNT_PATHS.create: return <AuthoritativeRegistrationPage />;
    case ACCOUNT_PATHS.createConfirm: return <RegistrationConfirmPage />;
    case ACCOUNT_PATHS.recovery: return <RecoveryRequestPage />;
    case ACCOUNT_PATHS.recoveryConfirm: return <RecoveryConfirmPage />;
    case ACCOUNT_PATHS.verify: return <VerifyEmailPage />;
    case ACCOUNT_PATHS.premium: return <PremiumPage />;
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

/* The Premium page's buttons carry the homepage's leading icons (decorative: the words are the name). */
const PREMIUM_BUTTON_ICON = { size: 18, strokeWidth: 2, 'aria-hidden': true } as const;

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
    void askPlanFacts().then((found) => {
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
          <a className="acct-button acct-button-primary" href={CHAT_PATH} data-testid="link-premium-open-chat"><MessageSquare {...PREMIUM_BUTTON_ICON} />Open the chat</a>
          <Link href={SECTION_PATHS.subscription} className="acct-button acct-button-secondary" data-testid="link-premium-billing"><CreditCard {...PREMIUM_BUTTON_ICON} />Plan & billing</Link>
        </div>
      </div>
    );
  } else if (session.state === 'signed-in') {
    status = (
      <div className="premium-status" data-testid="premium-status">
        <p className="premium-status-title">You’re on the Free plan.</p>
        <div className="acct-actions">
          <Link href={SECTION_PATHS.subscription} className="acct-button acct-button-primary premium-button-gold" data-testid="link-premium-upgrade"><Sparkles {...PREMIUM_BUTTON_ICON} />Upgrade to Kalillac Premium</Link>
          <a className="acct-link" href={CHAT_PATH} data-testid="link-premium-chat">Back to the chat</a>
        </div>
      </div>
    );
  } else if (session.state === 'signed-out') {
    status = (
      <div className="premium-status" data-testid="premium-status">
        <p className="premium-status-title">Premium is part of a Kalillac account.</p>
        <div className="acct-actions">
          <Link href={ACCOUNT_PATHS.create} className="acct-button acct-button-primary" data-testid="link-premium-create"><UserRound {...PREMIUM_BUTTON_ICON} />Create an account</Link>
          <Link href={signInFor(ACCOUNT_PATHS.premium)} className="acct-button acct-button-secondary" data-testid="link-premium-sign-in"><LogIn {...PREMIUM_BUTTON_ICON} />Sign in</Link>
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
                <span className="premium-card-mark" aria-hidden="true"><Crown size={24} strokeWidth={1.9} /></span>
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
