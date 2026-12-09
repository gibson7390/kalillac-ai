import { type ReactNode, type RefObject, Suspense, lazy, useCallback, useEffect, useRef, useState } from 'react';
import { flushSync } from 'react-dom';
import { ArrowRight, Clock, Info, Layers, Menu, Send, ShieldCheck, UserRound, X, Zap } from 'lucide-react';
import { type AroundNavHandler, Link, Route, Switch, Router as WouterRouter, useLocation } from 'wouter';
import { ErrorBoundary } from '@/components/error-boundary';
import NotFound from '@/pages/not-found';
import { updatePublicMetadata } from '@/public-identity';
import { ACCOUNT_PATHS, SECTION_PATHS, isAccountPath, sectionAt, updateAccountMetadata } from '@/account/account-routes';
import { type HandoffOrigin, SPACES_HREF, chatHref, currentSession, handoffOriginCurrent, prepareHandoffOrigin,
  signOut, spendHandoffOrigin, useCustomerSession } from '@/customer-session';
import { checkCustomer, recheckOnRestore } from '@/customer-check';
import { onAuthChange } from '@/auth-signal';
import { AppearanceControl } from '@/appearance-control';
import { SocialLinks } from '@/social-links';
import { DocumentStack } from '@/home/document-showcase';
import { ClosingAction, HowItWorks, type Offer, PremiumSection, TrustSection, type Viewer } from '@/home/home-sections';

// Account pages load only on /account routes: the homepage, Privacy and Terms
// never request their code or styles.
const AccountPages = lazy(() => import('@/account/account-pages'));
// The FAQ (site/src/faq) is withheld from the commercial release until it is accepted (owner, 2026-12-06): no route,
// link, built entry or sitemap entry reaches it. Its sources are kept; reverting the withholding commit restores it.

const brandLogoUrl = '/assets/kalillac-ai-logo.png';
// The same logo for dark backgrounds (the homepage's navy header): its navy turned white, its blue unchanged.
const brandLogoReversedUrl = '/assets/kalillac-ai-logo-reversed.png';

// A deployment that offers accounts says so with an attribute on each page's <html> element
// (data-kalillac-accounts="on", written by deploy/staging/build_webroot.py), exactly as it flags the chat
// page. Only then do the header, the mobile menu and the hero offer account entry points; a
// deployment without accounts shows none, so no visitor is sent to a page that cannot serve them. The
// homepage still makes no account request and loads no account code until a visitor follows a link.
const ACCOUNTS_OFFERED = document.documentElement.getAttribute('data-kalillac-accounts') === 'on';
// A files deployment marks its pages the same way (data-kalillac-files="on"): only then does the homepage
// name what Premium does with files.
const FILES_OFFERED = document.documentElement.getAttribute('data-kalillac-files') === 'on';

// The canonical chat workspace (../frontend), served at /app/. The homepage
// never loads or frames it: only Send opens it, with the draft.
const CHAT_PATH = '/app/';

// A real load of /app/ is the canonical chat in ../frontend; this site must
// never frame itself if it is ever served there.
const IS_FRAMED = (() => {
  try { return window.self !== window.top; } catch { return true; }
})();


/* A signed-in customer's way around (known only after an account page asked: customer-session.ts). Billing is
   a section of the account page, so the header does not repeat it; the chat's account menu links to it. */
function useCustomerNav(close: () => void) {
  const [, navigate] = useLocation();
  const { presence, returnTarget } = useCustomerSession();
  const [signingOut, setSigningOut] = useState(false);
  const signedIn = ACCOUNTS_OFFERED && presence === 'signed-in';
  const leave = async () => {
    if (signingOut) return;
    setSigningOut(true);
    const ok = await signOut();
    setSigningOut(false);
    close();
    if (ok) navigate(ACCOUNT_PATHS.signIn);
  };
  // Until the server has answered, the page claims neither: account entries keep their place, unseen.
  const pending = ACCOUNTS_OFFERED && presence === 'unknown';
  return { signedIn, pending, chat: chatHref(returnTarget), leave, signingOut };
}

/* One header for every page of the site (Phase 4C.1): the homepage's navy bar with the reversed logo. */
function SiteHeader() {
  const [open, setOpen] = useState(false);
  const toggle = useRef<HTMLButtonElement>(null);
  // Styling hook only: the header marks the current page's own link.
  const [location] = useLocation();
  const close = () => setOpen(false);
  const customer = useCustomerNav(close);
  useEffect(() => {
    if (!open) return;
    const escape = (event: KeyboardEvent) => {
      if (event.key !== 'Escape') return;
      event.preventDefault();
      close();
      toggle.current?.focus({ preventScroll: true });
    };
    document.addEventListener('keydown', escape);
    return () => document.removeEventListener('keydown', escape);
  }, [open]);
  return (
    <header className={`site-header site-header-dark${ACCOUNTS_OFFERED && !customer.signedIn ? ' site-header-full' : ''}`} data-route={location.slice(1) || 'home'} data-customer={customer.signedIn ? 'signed-in' : undefined}>
      <div className="container-wide site-header-inner">
        <Link href="/" className="brand" data-testid="link-home-brand" onClick={close} aria-label="Kalillac AI home">
          <img className="brand-logo" src={brandLogoReversedUrl} width={688} height={255} alt="Kalillac AI" />
        </Link>
        <nav className="site-nav" aria-label="Site navigation">
          {customer.signedIn ? <>
            <a href={customer.chat} className="nav-chat" data-testid="link-chat-nav"><svg viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="2" strokeLinecap="round" strokeLinejoin="round" aria-hidden="true" focusable="false"><path d="M20 12a8 8 0 0 1-11.6 7.1L4 20l1-4.2A8 8 0 1 1 20 12z"/></svg>Chat</a>
            <a href={SPACES_HREF} className="nav-link" data-testid="link-spaces-nav">My Spaces</a>
            <Link href={ACCOUNT_PATHS.overview} className="nav-link" data-testid="link-account-nav" aria-current={sectionAt(location) ? 'page' : undefined}>Account</Link>
            <button type="button" className="nav-link nav-sign-out" onClick={() => void customer.leave()} aria-disabled={customer.signingOut || undefined} data-testid="button-sign-out-nav">{customer.signingOut ? 'Signing out…' : 'Sign out'}</button>
          </> : <>
          <a href="/#product" className="nav-link" data-testid="link-product-nav">Features</a>
          <Link href="/privacy" className="nav-link" data-testid="link-privacy-nav">Privacy</Link>
          <a href="/#how-it-works" className="nav-link" data-testid="link-how-nav">How it works</a>
          {ACCOUNTS_OFFERED && <><a href="/#premium" className="nav-link" data-testid="link-premium-nav">Premium</a></>}
          <a href={CHAT_PATH} className="nav-chat nav-open-chat" data-testid="link-open-chat-nav"><svg viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="2" strokeLinecap="round" strokeLinejoin="round" aria-hidden="true" focusable="false"><path d="M20 12a8 8 0 0 1-11.6 7.1L4 20l1-4.2A8 8 0 1 1 20 12z"/></svg>Open chat</a>
          </>}
          {ACCOUNTS_OFFERED && <>
            {!customer.signedIn && <Link href={ACCOUNT_PATHS.signIn} className="nav-link nav-sign-in" data-account-pending={customer.pending || undefined} data-testid="link-sign-in-nav">Sign in</Link>}
            {!customer.signedIn && <Link href={ACCOUNT_PATHS.create} className="nav-account" data-account-pending={customer.pending || undefined} data-testid="link-create-account-nav">Create account</Link>}
          </>}
          <button ref={toggle} type="button" className="mobile-nav-toggle" onClick={() => setOpen(!open)} aria-expanded={open} aria-controls="mobile-site-menu" aria-label={open ? 'Close navigation menu' : 'Open navigation menu'} data-testid="button-mobile-menu">
            {open ? <X size={20} aria-hidden="true" /> : <Menu size={20} aria-hidden="true" />}
          </button>
        </nav>
      </div>
      {open && (
        <nav id="mobile-site-menu" className="mobile-site-menu" aria-label="Mobile navigation">
          {customer.signedIn ? <>
            <a href={customer.chat} onClick={close} data-testid="link-mobile-chat">Chat</a>
            <a href={SPACES_HREF} onClick={close} data-testid="link-mobile-spaces">My Spaces</a>
            <Link href={ACCOUNT_PATHS.overview} onClick={close} data-testid="link-mobile-account">Account</Link>
            <button type="button" className="mobile-menu-account" onClick={() => void customer.leave()} aria-disabled={customer.signingOut || undefined} data-testid="button-mobile-sign-out">{customer.signingOut ? 'Signing out…' : 'Sign out'}</button>
          </> : <>
          <a href={CHAT_PATH} onClick={close} className="mobile-menu-chat" data-testid="link-mobile-open-chat">Open chat</a>
          <a href="/#product" onClick={close} data-testid="link-mobile-product">Features</a>
          <Link href="/privacy" onClick={close} data-testid="link-mobile-privacy">Privacy</Link>
          <a href="/#how-it-works" onClick={close} data-testid="link-mobile-how">How it works</a>
          {ACCOUNTS_OFFERED && <><a href="/#premium" onClick={close} data-testid="link-mobile-premium">Premium</a></>}
          </>}
          {ACCOUNTS_OFFERED && <>
            {!customer.signedIn && <Link href={ACCOUNT_PATHS.signIn} onClick={close} className="mobile-menu-account" data-account-pending={customer.pending || undefined} data-testid="link-mobile-sign-in">Sign in</Link>}
            {!customer.signedIn && <Link href={ACCOUNT_PATHS.create} onClick={close} data-account-pending={customer.pending || undefined} data-testid="link-mobile-create-account">Create account</Link>}
          </>}
        </nav>
      )}
    </header>
  );
}

/* The company that owns Kalillac AI, as the owner approved it for the footer (Phase 4B). Named once, here. */
const COMPANY = 'Aroge Tech LLC';

/* The footer. Away from the homepage (whose composition is fixed) it also holds the appearance control, so every
   page of the site can change it. */
function SiteFooter({ appearance = true }: { appearance?: boolean }) {
  return (
    <footer className="site-footer">
      <div className="container-wide footer-inner">
        <div className="footer-brand">{/* The link names itself: one of its two logos is hidden in each appearance, so neither image may carry the name. */}
          <Link href="/" className="brand" data-testid="link-footer-home" aria-label="Kalillac AI home"><img className="brand-logo brand-logo-on-light" src={brandLogoUrl} width={2059} height={763} alt="" /><img className="brand-logo brand-logo-on-dark" src={brandLogoReversedUrl} width={688} height={255} alt="" /></Link>
          <p className="footer-company" data-testid="footer-company"><span className="footer-company-name">{COMPANY}</span><span>A more private, helpful internet.</span></p></div>
        <nav className="footer-links" aria-label="Footer navigation">
          <a href={CHAT_PATH} data-testid="link-footer-chat">Open chat</a>
          <a href="/#product" data-testid="link-footer-product">Features</a>
          <a href="/#how-it-works" data-testid="link-footer-how">How it works</a>
          {/* The Premium page exists only where accounts are offered, and so does the footer's link to Premium's billing
              terms: a deployment without accounts advertises no Premium. (No Help Center link: the FAQ is withheld.) */}
          {ACCOUNTS_OFFERED && <Link href={ACCOUNT_PATHS.premium} data-testid="link-footer-premium">Premium</Link>}
          <Link href="/privacy" data-testid="link-footer-privacy">Privacy</Link>
          <Link href="/terms" data-testid="link-footer-terms">Terms</Link>
          {ACCOUNTS_OFFERED && <Link href="/premium-terms" data-testid="link-footer-premium-terms">Premium terms</Link>}
        </nav>
        <SocialLinks />
      </div>
      <div className="container-wide footer-bottom"><span data-testid="footer-copyright">&copy; 2026 {COMPANY}. All rights reserved. &middot; Adults 18+</span><span>Kalillac can make mistakes. Verify important information.</span></div>
      {appearance && <div className="container-wide footer-appearance"><span id="footer-appearance-label">Appearance</span><AppearanceControl labelledBy="footer-appearance-label" /></div>}
    </footer>
  );
}

function prefersReducedMotion(): boolean {
  return typeof window.matchMedia === 'function' &&
    window.matchMedia('(prefers-reduced-motion: reduce)').matches;
}

/* The homepage and the chat at /app/ are separate documents, and only Send
   moves a draft between them: one versioned envelope in this tab's
   sessionStorage holding the trimmed draft, a random single-use nonce and its
   creation time. ../frontend/app.js removes it before sending the message,
   and only a valid, fresh, unused envelope is ever sent. This page never
   contacts the chat service, and stores nothing else -- except, when it
   cannot remove an envelope it takes back, a withdrawn marker in its place
   that holds the nonce and this document's random identity, and no message;
   and, on an accounts deployment, a record of which account this page showed
   (HANDOFF_FROM_KEY: a one-way tag, "no account" or "unknown"; no address or id).
   It only reads app.js's ledger of the
   nonces the chat has taken. The keys, shapes and limits must match app.js. */
const HANDOFF_KEY = 'kalillac.handoff';
const HANDOFF_LEDGER_KEY = 'kalillac.handoff.ledger';
const HANDOFF_LEDGER_MAX = 32;
const HANDOFF_VERSION = 1;
// After this the chat never takes an envelope (app.js's HANDOFF_MAX_AGE_MS).
const HANDOFF_MAX_AGE_MS = 60_000;
/* How long app.js keeps a taken nonce in its ledger: an entry expires at the
   envelope's createdAt plus this (app.js's HANDOFF_RETAIN_MS). */
const HANDOFF_RETAIN_MS = HANDOFF_MAX_AGE_MS + 5_000;
/* After Send, how long this page waits for the chat to open before giving the
   draft back. app.js never sends an envelope 8 seconds old or older
   (HANDOFF_SEND_MS), so by then the chat cannot send it any more. */
const HANDOFF_STALL_MS = 10_000;
// The chat service's own limit (MAX_INPUT_CHARS), in code points of the trimmed message.
const MESSAGE_MAX_CHARS = 4000;
const NONCE = /^[0-9a-f]{32}$/;
/* Accounts deployments only (Phase 4C.2): beside the envelope, which account this page showed when Send was pressed
   -- { v: 1, nonce, from }, bound to that envelope by its nonce; from being "no account" or a single-use one-way tag
   (customer-session.ts prepareHandoffOrigin: no address or id, but still account-associated, pseudonymous data). It
   is a consistency check only, never authentication. app.js reads and removes it with the envelope, and uses the
   message only for the account its own answer confirms is the same: sent by itself when that is confirmed in time,
   otherwise placed for the customer's own Send. A message whose account cannot be confirmed, or that belongs to
   another account, is neither shown nor sent there; so this page never writes an envelope without a verified record
   beside it (Phase 4C.2 submission lifecycle): it waits for the origin first, keeping the text. */
const HANDOFF_FROM_KEY = 'kalillac.handoff.from';
/* One deadline for a Send, from the moment it is pressed (Phase 4C.2 account recheck correction): the account answer
   (including a recheck), the tag and writing the handoff all fall within it, or the text is given back with an
   explanation and only a new Send can try again. */
const HANDOFF_PREPARE_MS = 10_000;

// Writes the record and reads it back: whether it is stored exactly. (No record is ever left half-written.)
function writeHandoffAccount(nonce: string, origin: HandoffOrigin): boolean {
  const record = JSON.stringify({ v: 1, nonce, from: origin.value });
  try {
    window.sessionStorage.setItem(HANDOFF_FROM_KEY, record);
    return window.sessionStorage.getItem(HANDOFF_FROM_KEY) === record;
  } catch {
    return false;
  }
}

function forgetHandoffAccount() {
  if (!ACCOUNTS_OFFERED) return;
  try { window.sessionStorage.removeItem(HANDOFF_FROM_KEY); } catch { /* the chat removes it too */ }
}

type HandoffEnvelope = { v: number; draft: string; nonce: string; createdAt: number };
/* A handoff this page answers for: the exact draft, its envelope's nonce and
   time -- and whether a withdrawal this page could not confirm may have
   removed the envelope, so that its absence no longer shows the chat took it. */
type Handoff = Pick<HandoffEnvelope, 'draft' | 'nonce' | 'createdAt'> & { mayBeGone?: boolean };

function codePoints(text: string): number { return Array.from(text).length; }

function newNonce(): string {
  const bytes = new Uint8Array(16);
  crypto.getRandomValues(bytes);
  return Array.from(bytes, byte => byte.toString(16).padStart(2, '0')).join('');
}

/* This document's own random identity, in page memory only: a new one for
   every load or reload of the homepage, the same one when the browser restores
   this very page from its back/forward cache. A withdrawn marker carries the
   identity of the document that wrote it, so only that document can give its
   draft back -- never another homepage holding the same handoff. */
const DOCUMENT_ID = newNonce();

/* What this tab's envelope key holds, read without changing it: nothing, an
   unreadable store, a well-formed envelope (of any age), the marker of an
   envelope a homepage document withdrew (and which one), or something else. */
type Seen = { kind: 'absent' | 'unreadable' | 'other' } | { kind: 'withdrawn'; nonce: string; by: string }
  | { kind: 'envelope'; envelope: HandoffEnvelope };

function readEnvelope(): Seen {
  let raw: string | null;
  try { raw = window.sessionStorage.getItem(HANDOFF_KEY); } catch { return { kind: 'unreadable' }; }
  if (raw === null) return { kind: 'absent' };
  try {
    const value: unknown = JSON.parse(raw);
    if (!value || typeof value !== 'object' || Array.isArray(value)) return { kind: 'other' };
    const marker = value as { v?: unknown; withdrawn?: unknown; by?: unknown };
    if (Object.keys(marker).sort().join() === 'by,v,withdrawn' && marker.v === HANDOFF_VERSION
        && typeof marker.withdrawn === 'string' && NONCE.test(marker.withdrawn)
        && typeof marker.by === 'string' && NONCE.test(marker.by)) {
      return { kind: 'withdrawn', nonce: marker.withdrawn, by: marker.by };
    }
    const envelope = value as HandoffEnvelope;
    if (Object.keys(envelope).sort().join() !== 'createdAt,draft,nonce,v' || envelope.v !== HANDOFF_VERSION
        || typeof envelope.draft !== 'string' || typeof envelope.nonce !== 'string' || !NONCE.test(envelope.nonce)
        || !Number.isSafeInteger(envelope.createdAt) || !envelope.draft.trim()
        || codePoints(envelope.draft) > MESSAGE_MAX_CHARS) return { kind: 'other' };
    return { kind: 'envelope', envelope };
  } catch {
    return { kind: 'other' };
  }
}

/* Withdraws the envelope with this nonce: it is removed or, when removal
   fails or has no effect, overwritten with a withdrawn marker naming this
   document -- no message, which app.js discards like any invalid value -- and
   either is confirmed by reading storage back. 'kept' when neither took
   effect; 'unchecked' when the confirming read failed. */
function withdrawEnvelope(nonce: string): 'withdrawn' | 'kept' | 'unchecked' {
  forgetHandoffAccount();
  let removed = false;
  try { window.sessionStorage.removeItem(HANDOFF_KEY); removed = true; } catch { /* overwrite it instead */ }
  if (removed) {
    try { if (window.sessionStorage.getItem(HANDOFF_KEY) === null) return 'withdrawn'; } catch { return 'unchecked'; }
  }
  const marker = JSON.stringify({ v: HANDOFF_VERSION, withdrawn: nonce, by: DOCUMENT_ID });
  try { window.sessionStorage.setItem(HANDOFF_KEY, marker); } catch { return 'kept'; }
  try { return window.sessionStorage.getItem(HANDOFF_KEY) === marker ? 'withdrawn' : 'kept'; } catch { return 'unchecked'; }
}

// Removes what holds no message (a withdrawn marker, or a value that is no valid envelope); failure is harmless.
function discardEnvelope() {
  try { window.sessionStorage.removeItem(HANDOFF_KEY); } catch { /* the chat discards it too */ }
}

/* The nonces the chat has taken, each with its expiry -- app.js's ledger,
   read without changing it and validated exactly as app.js validates it -- or
   null when it cannot be read or is not exactly that shape: then who has a
   handoff cannot be told. */
function takenNonces(): Map<string, number> | null {
  let raw: string | null;
  try { raw = window.sessionStorage.getItem(HANDOFF_LEDGER_KEY); } catch { return null; }
  if (raw === null) return new Map();
  try {
    const ledger: unknown = JSON.parse(raw);
    if (!ledger || typeof ledger !== 'object' || Array.isArray(ledger)) return null;
    const { v, entries } = ledger as { v?: unknown; entries?: unknown };
    if (Object.keys(ledger).sort().join() !== 'entries,v' || v !== 1 || !Array.isArray(entries)
        || entries.length > HANDOFF_LEDGER_MAX) return null;
    const nonces = new Map<string, number>();
    for (const entry of entries as unknown[]) {
      if (!entry || typeof entry !== 'object' || Array.isArray(entry)) return null;
      const { n, x } = entry as { n?: unknown; x?: unknown };
      if (Object.keys(entry).sort().join() !== 'n,x' || typeof n !== 'string' || !NONCE.test(n)
          || !Number.isSafeInteger(x) || (x as number) <= 0 || nonces.has(n)) return null;
      nonces.set(n, x as number);
    }
    return nonces;
  } catch {
    return null;
  }
}

/* Whether a nonce missing from the ledger may have been listed and pruned
   since. app.js prunes an entry only when it records a later handoff at or
   after the entry's expiry (createdAt + HANDOFF_RETAIN_MS), and that later
   entry expires after it. So before that expiry nothing can have been pruned,
   and after it only a ledger holding an entry that expires later may have
   lost this one. */
function mayHaveBeenPruned(taken: Map<string, number>, handoff: Handoff): boolean {
  const expiry = handoff.createdAt + HANDOFF_RETAIN_MS;
  if (Date.now() < expiry) return false;
  for (const x of taken.values()) if (x > expiry) return true;
  return false;
}

/* Who has this handoff now. The chat's ledger decides first, and for good: a
   nonce in it is the chat's even while its envelope is still here (app.js
   records the nonce before it shows or sends the draft, even when it could
   not remove the envelope). The chat records every envelope it takes unless
   it removed it, so an envelope of this nonce still here, or this page's
   withdrawn marker, is the page's -- and an envelope gone within the time the
   chat takes envelopes, when this page did not remove it, is the chat's. A
   nonce missing from the ledger shows the chat never took it only while it
   cannot have been pruned ('too-old' otherwise; a withdrawn marker still
   shows this page withdrew it). Anything else -- an unreadable or malformed
   ledger or store, a replaced envelope, a removal this page may have made
   itself, an envelope gone after the chat's acceptance window -- cannot be
   told. A withdrawn marker is this page's only when it names this document;
   one written by another homepage document ('elsewhere') shows that document
   took the draft back, so this page must not offer it too. */
type Owner = 'chat' | 'untaken' | 'withdrawn' | 'elsewhere' | 'unknown' | 'too-old';

function ownerOf(handoff: Handoff): Owner {
  const taken = takenNonces();
  if (taken === null) return 'unknown';
  if (taken.has(handoff.nonce)) return 'chat';
  const seen = readEnvelope();
  if (seen.kind === 'withdrawn' && seen.nonce === handoff.nonce) {
    return seen.by === DOCUMENT_ID ? 'withdrawn' : 'elsewhere';
  }
  if (mayHaveBeenPruned(taken, handoff)) return 'too-old';
  if (seen.kind === 'envelope' && seen.envelope.nonce === handoff.nonce) return 'untaken';
  if (seen.kind === 'absent' && !handoff.mayBeGone && Date.now() - handoff.createdAt < HANDOFF_MAX_AGE_MS) {
    return 'chat';
  }
  return 'unknown';
}

const DEFAULT_PLACEHOLDER = 'Message Kalillac AI…';
const COPY_TOO_LONG = 'That message is too long. Please shorten it and try again.';
// A Send on an accounts deployment waits for the account check (Phase 4C.2 submission lifecycle): the text stays here.
const COPY_PREPARING = 'Getting your message ready…';
const COPY_PREPARE_FAILED: Record<'unconfirmed' | 'preparation' | 'changed' | 'timeout', string> = {
  unconfirmed: 'Kalillac couldn’t confirm which account you’re using, so your message hasn’t been sent. '
    + 'It’s still here. Press Send to try again.',
  preparation: 'Kalillac couldn’t prepare your message to send from this page, so it hasn’t been sent. '
    + 'It’s still here. Press Send to try again, or open the chat and send it there.',
  changed: 'The account signed in on this browser changed, so your message hasn’t been sent. It’s still here. '
    + 'Check the account shown on this page, then press Send.',
  timeout: 'Checking your account is taking longer than expected, so your message hasn’t been sent. '
    + 'It’s still here. Press Send to try again.',
};
const COPY_STORAGE_FAILED = 'Your message wasn’t sent: this browser didn’t let the page pass it to the chat. '
  + 'It is still here. Try again, or open the chat and paste it there.';
const COPY_RETURNED = 'Your message wasn’t sent. It is back in the message box.';
const COPY_STALLED = 'The chat didn’t open, so your message wasn’t sent. It is back in the message box.';
/* Read-only notices, for a draft this page keeps but cannot give back: until
   a later showing can withdraw it, or can tell who has it. */
const COPY_HELD = 'Your message hasn’t been sent, but this browser didn’t let the page withdraw it from the chat. '
  + 'So that it can’t be sent twice, it stays here read-only. You can still select and copy it.';
const COPY_STALLED_HELD = 'The chat didn’t open, so your message wasn’t sent, but this browser didn’t let the page '
  + 'withdraw it. So that it can’t be sent twice, it stays here read-only. You can still select and copy it.';
const COPY_HELD_UNKNOWN = 'This browser didn’t let the page check whether the chat took your message. So that it '
  + 'can’t be sent twice, it stays here read-only. You can still select and copy it.';
const COPY_HELD_TOO_OLD = 'This page can no longer check whether the chat took your message, because the chat has '
  + 'taken a newer one since. So that it can’t be sent twice, it stays here read-only. You can still select and '
  + 'copy it.';
const COPY_HELD_ELSEWHERE = 'Another Kalillac page in this tab took this message back. So that it can’t be sent '
  + 'twice, it stays here read-only. You can still select and copy it.';
type HoldKind = 'unsent' | 'stalled' | 'unknown' | 'too-old' | 'elsewhere';
const COPY_HOLD: Record<HoldKind, string> = {
  unsent: COPY_HELD, stalled: COPY_STALLED_HELD, unknown: COPY_HELD_UNKNOWN, 'too-old': COPY_HELD_TOO_OLD,
  elsewhere: COPY_HELD_ELSEWHERE,
};
// The read-only hold for an owner this page cannot give the draft back to.
function holdFor(owner: Owner): HoldKind {
  return owner === 'too-old' || owner === 'elsewhere' ? owner : 'unknown';
}

/* The chat's own empty-state examples and icons (../frontend/index.html). */
const starters = [
  { kind: 'research', title: 'Research the current web', description: 'Get up-to-date information with sources.',
    example: 'Find this week’s biggest technology stories', icon: <><circle cx="10.5" cy="10.5" r="7.5"/><path d="m16 16 5 5"/></> },
  { kind: 'writing', title: 'Write and revise', description: 'Improve your writing, brainstorm, and get feedback.',
    example: 'Draft a professional email',
    icon: <><path d="M14 2H6a2 2 0 0 0-2 2v16a2 2 0 0 0 2 2h12a2 2 0 0 0 2-2V8Z"/><path d="M14 2v6h6M8 13h8M8 17h6"/></> },
  { kind: 'code', title: 'Code and debug', description: 'Build, fix, and explain code in plain language.',
    example: 'Build a simple Python password generator', icon: <path d="m8 5-7 7 7 7m8-14 7 7-7 7"/> },
  { kind: 'learning', title: 'Learn anything', description: 'Get clear explanations on complex topics.',
    example: 'Explain how encryption works', icon: <path d="M9 18h6M9 22h6M9 14c-1-1-3-3-3-6a6 6 0 0 1 12 0c0 3-2 5-3 6v1H9Z"/> },
];

function ChatIcon({ className, children }: { className?: string; children: ReactNode }) {
  return <svg className={className} viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth={2} strokeLinecap="round"
    strokeLinejoin="round" aria-hidden="true" focusable="false">{children}</svg>;
}

type ComposerNotice = { kind: 'status' | 'alert'; text: string } | null;

/* The homepage composer: a real message box on this page. Typing, editing,
   clearing and the examples never navigate, store or send anything; Send
   alone hands the trimmed draft to /app/, once. The sent draft leaves the box
   before the page can be cached, so Back never shows it again as unsent, and
   a draft the chat never took comes back with a notice. */
function HomeComposer({ slotRef, inputRef }: { slotRef: RefObject<HTMLDivElement | null>;
  inputRef: RefObject<HTMLTextAreaElement | null> }) {
  const [draft, setDraft] = useState('');
  const [placeholder, setPlaceholder] = useState(DEFAULT_PLACEHOLDER);
  const [notice, setNotice] = useState<ComposerNotice>(null);
  const [handingOff, setHandingOff] = useState(false);
  const draftRef = useRef(draft);
  draftRef.current = draft;
  const handingOffRef = useRef(false);
  /* A Send waiting for its origin (accounts deployments): the number of the Send it belongs to, or 0. Editing the
     text, leaving the page, or a later showing cancels it; only the current one may write and navigate. */
  const [preparing, setPreparing] = useState(false);
  const preparingRef = useRef(0);
  const sends = useRef(0);
  /* The handoff this page answers for, from Send until the chat has taken it
     or this page has confirmed its withdrawal: a chat that never opens, and a
     Back before the chat took it, give back exactly this draft. Leaving the
     page keeps it; only timers stop. */
  const pending = useRef<Handoff | null>(null);
  const stallTimer = useRef<number | null>(null);
  const composing = useRef(false);

  const message = draft.trim();
  const length = codePoints(message);
  const tooLong = length > MESSAGE_MAX_CHARS;
  const canSend = message.length > 0 && !tooLong && !handingOff && !preparing;

  const stopTimers = useCallback(() => {
    if (stallTimer.current !== null) window.clearTimeout(stallTimer.current);
    stallTimer.current = null;
    // A Send still waiting for its origin ends too: leaving, or being shown again, never sends it later.
    preparingRef.current = 0;
    setPreparing(false);
  }, []);

  const unlock = useCallback(() => {
    stopTimers();
    handingOffRef.current = false;
    setHandingOff(false);
  }, [stopTimers]);

  // The box is the draft's only home again, with this notice.
  const giveBack = useCallback((text: string, next: ComposerNotice) => {
    pending.current = null;
    unlock();
    setDraft(text);
    setNotice(next);
  }, [unlock]);

  /* A handoff this page cannot give back stays here, read-only: one the chat
     has not taken but this page could not confirm it withdrew ('unsent', or
     'stalled' after the chat failed to open), one whose owner cannot be told
     ('unknown'), or one too old to check ('too-old'). None is released by
     time: even once the chat can no longer take it, an envelope this page
     could not withdraw may still be here for another page to give back. Only
     a later showing of this page that withdraws it, or can tell who has it,
     decides. */
  const hold = useCallback((handoff: Handoff, kind: HoldKind) => {
    stopTimers();
    pending.current = handoff;
    handingOffRef.current = true;
    setHandingOff(true);
    setDraft(handoff.draft);
    setNotice({ kind: 'alert', text: COPY_HOLD[kind] });
  }, [stopTimers]);

  /* Withdraws a handoff the chat has not taken: a confirmed withdrawal gives
     the draft back as unsent; otherwise the draft is held. */
  const takeBack = useCallback((handoff: Handoff, stalled: boolean) => {
    const withdrawal = withdrawEnvelope(handoff.nonce);
    if (withdrawal === 'withdrawn') {
      giveBack(handoff.draft, { kind: 'status', text: stalled ? COPY_STALLED : COPY_RETURNED });
    } else {
      hold({ ...handoff, mayBeGone: handoff.mayBeGone || withdrawal === 'unchecked' }, stalled ? 'stalled' : 'unsent');
    }
  }, [giveBack, hold]);

  /* On every showing of this page -- a load, a reload, or a Back that
     restores it from the cache -- decide who has the draft. */
  const reclaim = useCallback(() => {
    stopTimers();
    const mine = pending.current;
    if (mine) {
      const owner = ownerOf(mine);
      if (owner === 'chat') {
        // The chat took ownership: the page is clean, and the chat's envelope is left alone.
        giveBack('', null);
      } else if (owner === 'withdrawn') {
        discardEnvelope();
        giveBack(mine.draft, { kind: 'status', text: COPY_RETURNED });
      } else if (owner === 'untaken') {
        takeBack(mine, false);
      } else {
        // Nothing is removed unread, and the draft is not offered as a second copy.
        hold(mine, holdFor(owner));
      }
      return;
    }
    /* Not this page's own handoff: a valid envelope, of any age, is never
       discarded. One the chat took is left to it; one it has not taken is
       withdrawn and given back -- or, until that can be confirmed, or while who
       has it cannot be told, kept here read-only. */
    const seen = readEnvelope();
    if (seen.kind === 'envelope' && draftRef.current === '') {
      const { draft: found, nonce, createdAt } = seen.envelope;
      const handoff: Handoff = { draft: found, nonce, createdAt };
      const owner = ownerOf(handoff);
      if (owner === 'chat') {
        unlock();
        setNotice(null);
      } else if (owner === 'untaken') {
        takeBack(handoff, false);
      } else {
        hold(handoff, holdFor(owner));
      }
      return;
    }
    // Only what holds no message is removed: a withdrawn marker, or a value that is no valid envelope.
    if (seen.kind === 'withdrawn' || seen.kind === 'other') discardEnvelope();
    unlock();
    setNotice(null);
  }, [giveBack, hold, stopTimers, takeBack, unlock]);

  /* The chat did not open in time. This page has been showing since Send,
     so no chat has taken the draft: it comes back from page memory and the
     envelope is withdrawn, whether or not storage can still be read -- or,
     when the withdrawal cannot be confirmed, the draft stays here read-only.
     The navigation still on its way is
     stopped, so this page and the draft stay even where the browser would
     not keep the page for Back. */
  const recover = useCallback(() => {
    const mine = pending.current;
    if (!mine) return;
    window.stop();
    takeBack(mine, true);
  }, [takeBack]);

  useEffect(() => {
    const onShow = () => reclaim();
    // Leaving the page stops the timers; the pending handoff stays until the next showing decides.
    const onHide = () => stopTimers();
    window.addEventListener('pageshow', onShow);
    window.addEventListener('pagehide', onHide);
    reclaim();
    return () => {
      window.removeEventListener('pageshow', onShow);
      window.removeEventListener('pagehide', onHide);
      stopTimers();
    };
  }, [reclaim, stopTimers]);

  // The box grows with its text up to its CSS maximum, then scrolls.
  useEffect(() => {
    const input = inputRef.current;
    if (!input) return;
    input.style.height = 'auto';
    input.style.height = `${Math.min(input.scrollHeight, 220)}px`;
  }, [draft, inputRef]);

  /* Send, from the button, Enter or the form alike. Without accounts the message is handed over at once, as before.
     With accounts each Send is one submission intent, numbered (preparingRef), bound to the account context it was
     pressed in and to one deadline (prepareHandoffOrigin, customer-session.ts). While it waits for its origin (who is
     signed in, that account's tag) the text stays in the box, editable, with a status; a second Send meanwhile does
     nothing. When the page could not say who is signed in, the intent asks again itself and is bound to that answer,
     never to a later one, and never waits for the plan. Editing, leaving or a later showing cancels it; an account
     change or the deadline ends it with an explanation. Only the intent still current writes the handoff, checked
     right before writing and again before the box is cleared and the chat opened. */
  const send = () => {
    if (handingOffRef.current || preparingRef.current) return;
    const text = draftRef.current.trim();
    if (!text) return;
    if (codePoints(text) > MESSAGE_MAX_CHARS) { setNotice({ kind: 'alert', text: COPY_TOO_LONG }); return; }
    if (!ACCOUNTS_OFFERED) {
      handOver(text, null, () => true);
      return;
    }
    const mine = ++sends.current;
    preparingRef.current = mine;
    setPreparing(true);
    setNotice({ kind: 'status', text: COPY_PREPARING });
    // An account check that could not answer is asked again by this Send, within its deadline.
    const recheck = currentSession().presence === 'unresolved' ? checkCustomer : null;
    void prepareHandoffOrigin(HANDOFF_PREPARE_MS, recheck).then((origin) => {
      if (preparingRef.current !== mine) return;                  // Edited, left, or shown again: cancelled.
      if (draftRef.current.trim() !== text) { endPreparing(); setNotice(null); return; }
      if (origin.kind === 'unavailable') {
        endPreparing();
        setNotice({ kind: 'alert', text: COPY_PREPARE_FAILED[origin.reason] });
        return;
      }
      handOver(text, origin, () => preparingRef.current === mine && handoffOriginCurrent(origin));
    });
  };

  const endPreparing = () => {
    preparingRef.current = 0;
    setPreparing(false);
  };

  /* Writes the handoff (record, then envelope, each confirmed), then clears the box and opens the chat. `current` says
     whether the Send is still the current intent with its origin still valid; it is asked right before writing and
     again before the box is cleared and the chat opened. Any failure removes what was written and leaves the text in
     the box with an explanation. */
  const handOver = (text: string, origin: HandoffOrigin | null, current: () => boolean) => {
    if (handingOffRef.current) return;
    if (!current()) {
      endPreparing();
      setNotice({ kind: 'alert', text: COPY_PREPARE_FAILED.changed });
      return;
    }
    handingOffRef.current = true;
    const envelope: HandoffEnvelope = { v: HANDOFF_VERSION, draft: text, nonce: newNonce(), createdAt: Date.now() };
    const serialized = JSON.stringify(envelope);
    // Before the envelope, so the chat never finds one without it.
    const recorded = origin === null || writeHandoffAccount(envelope.nonce, origin);
    let stored = false;
    if (recorded) {
      try {
        window.sessionStorage.setItem(HANDOFF_KEY, serialized);
        stored = window.sessionStorage.getItem(HANDOFF_KEY) === serialized;
      } catch {
        stored = false;
      }
    }
    const stillCurrent = !stored || current();
    // Once a write was tried, the tag is spent, whatever follows.
    if (origin !== null) spendHandoffOrigin(origin);
    endPreparing();
    if (!stored || !stillCurrent) {
      forgetHandoffAccount();
      try { window.sessionStorage.removeItem(HANDOFF_KEY); } catch { /* nothing was stored */ }
      handingOffRef.current = false;
      setNotice({ kind: 'alert', text: stored ? COPY_PREPARE_FAILED.changed : COPY_STORAGE_FAILED });
      return;
    }
    pending.current = { draft: text, nonce: envelope.nonce, createdAt: envelope.createdAt };
    // Synchronously, so the page the browser may cache already has an empty box.
    flushSync(() => {
      setDraft('');
      setPlaceholder(DEFAULT_PLACEHOLDER);
      setHandingOff(true);
      setNotice({ kind: 'status', text: 'Opening the chat…' });
    });
    stallTimer.current = window.setTimeout(recover, HANDOFF_STALL_MS);
    window.location.assign(CHAT_PATH);
  };

  const clearDraft = () => {
    setDraft('');
    setPlaceholder(DEFAULT_PLACEHOLDER);
    setNotice({ kind: 'status', text: 'Draft cleared.' });
    inputRef.current?.focus({ preventScroll: true });
  };

  /* An example focuses the box. An empty box shows it as a suggestion; a
     draft is never replaced. */
  const suggest = (example: string) => {
    if (draftRef.current === '') setPlaceholder(`Try: ${example}`);
    inputRef.current?.focus({ preventScroll: true });
  };

  return (
    <div id="chat" className="home-composer-slot" ref={slotRef}>
      <section className="home-composer" aria-labelledby="home-composer-title" data-testid="home-composer">
        <div className="hc-head">
          <h2 id="home-composer-title" className="hc-title">What are you working on?</h2>
          <p className="hc-line">Bring a difficult question, a rough draft, broken code, or something current.</p>
        </div>
        <form className="hc-form" autoComplete="off" noValidate onSubmit={event => { event.preventDefault(); send(); }}>
          <div className="hc-shell" data-busy={handingOff || preparing || undefined}
            onMouseDown={event => {
              // The box's own padding is part of the typing area.
              if (event.button !== 0 || (event.target as HTMLElement).closest('button, textarea, a')) return;
              event.preventDefault();
              inputRef.current?.focus({ preventScroll: true });
            }}>
            <label htmlFor="home-composer-input" className="sr-only">Message Kalillac AI</label>
            <textarea id="home-composer-input" ref={inputRef} className="hc-input" rows={2} value={draft}
              placeholder={placeholder} autoComplete="off" spellCheck enterKeyHint="send" readOnly={handingOff}
              aria-describedby="home-composer-hint" aria-invalid={tooLong || undefined} data-testid="input-home-composer"
              onChange={event => {
                setDraft(event.target.value);
                setNotice(null);
                // Editing while a Send waits for its origin cancels that Send: only the text as sent was prepared.
                if (preparingRef.current) endPreparing();
              }}
              onCompositionStart={() => { composing.current = true; }}
              onCompositionEnd={() => { composing.current = false; }}
              onKeyDown={event => {
                if (event.key !== 'Enter' || event.shiftKey) return;
                // An IME is still composing: Enter confirms its text, never sends.
                if (event.nativeEvent.isComposing || composing.current || event.keyCode === 229) return;
                // On touch keyboards Enter is a new line; the Send button sends.
                if (typeof window.matchMedia === 'function' && window.matchMedia('(pointer: coarse)').matches) return;
                event.preventDefault();
                send();
              }} />
            <div className="hc-actions">
              <button type="button" className="hc-clear" disabled={draft === '' || handingOff} onClick={clearDraft}
                data-testid="button-home-clear">
                <ChatIcon><path d="M18 6 6 18M6 6l12 12"/></ChatIcon><span>Clear draft</span>
              </button>
              {length > MESSAGE_MAX_CHARS - 400 &&
                <span className={`hc-count${tooLong ? ' is-over' : ''}`} data-testid="home-composer-count">
                  {length.toLocaleString('en-US')} / {MESSAGE_MAX_CHARS.toLocaleString('en-US')}</span>}
              <button type="submit" className="hc-send" aria-label="Send message" title="Send" disabled={!canSend}
                data-testid="button-home-send"><Send size={22} strokeWidth={2} aria-hidden="true"/></button>
            </div>
          </div>
          <p id="home-composer-hint" className="hc-hint"><Info size={18} strokeWidth={2} aria-hidden="true"/>Nothing is sent until you press Send. Sending opens the chat.</p>
          <p className="hc-notice" role="status" aria-live="polite" data-testid="home-composer-status">
            {notice?.kind === 'status' ? notice.text : tooLong ? COPY_TOO_LONG : ''}</p>
          <p className="hc-notice hc-notice-alert" role="alert" data-testid="home-composer-alert">
            {notice?.kind === 'alert' ? notice.text : ''}</p>
        </form>
        <div className="hc-starter">
          <p className="hc-starter-label" id="home-examples-label">Or start with an example</p>
          <div className="hc-cards" role="group" aria-labelledby="home-examples-label">
            {starters.map(({ kind, title, description, example, icon }) => (
              <button key={kind} type="button" className={`hc-card hc-card-${kind}`} data-testid="home-card" data-kind={kind}
                aria-label={title} aria-describedby={`hc-card-${kind}-description`} onClick={() => suggest(example)}>
                <span className="hc-card-icon"><ChatIcon>{icon}</ChatIcon></span>
                <span className="hc-card-copy"><span className="hc-card-title">{title}</span>
                  <span className="hc-card-description" id={`hc-card-${kind}-description`}>{description}</span></span>
              </button>))}
          </div>
        </div>
      </section>
    </div>
  );
}

/* Bring the composer to just below the sticky header when it is not already
   fully visible there -- smoothly, or at once under reduced motion -- then
   focus it without a second, browser-generated jump. Never navigates. */
function focusComposer(slot: HTMLElement | null, input: HTMLTextAreaElement | null) {
  if (!slot || !input) return;
  const header = document.querySelector('.site-header');
  const headerBottom = header ? header.getBoundingClientRect().bottom : 0;
  const offset = parseFloat(getComputedStyle(slot).scrollMarginTop) || headerBottom;
  const box = input.closest('.hc-shell') ?? input;
  const rect = box.getBoundingClientRect();
  const fullyVisible = rect.top >= headerBottom && rect.bottom <= window.innerHeight;
  if (!fullyVisible) {
    window.scrollTo({
      top: Math.max(0, window.scrollY + slot.getBoundingClientRect().top - offset),
      // 'auto' (not the newer 'instant', which older browsers reject) is immediate:
      // under reduced motion the site CSS forces scroll-behavior: auto.
      behavior: prefersReducedMotion() ? 'auto' : 'smooth',
    });
  }
  input.focus({ preventScroll: true });
}

/* On a deployment that offers accounts, the public pages ask the server who is here (customer-check.ts: the account
   pages' own client and endpoints), once per showing; a page restored by Back asks again. Without accounts nothing
   is asked. */
function useCustomerCheck() {
  useEffect(() => {
    if (!ACCOUNTS_OFFERED) return;
    void checkCustomer();
    window.addEventListener('pageshow', recheckOnRestore);
    // Another window signed in or out: customer-session.ts has already forgotten the answer; ask again.
    const stop = onAuthChange(() => {}, () => void checkCustomer());
    return () => { window.removeEventListener('pageshow', recheckOnRestore); stop(); };
  }, []);
}

/* Who the homepage is speaking to, from the server's answers (customer-session.ts). 'pending' until it has answered;
   a signed-in customer's plan is 'checking' until the entitlement answers, and 'unresolved' if it could not. */
function useViewer(): Viewer {
  const { presence, plan } = useCustomerSession();
  if (!ACCOUNTS_OFFERED) return { kind: 'visitor' };
  if (presence === 'unknown') return { kind: 'pending' };
  if (presence !== 'signed-in') return { kind: 'visitor' };
  return { kind: 'customer', plan: plan === 'unknown' ? 'checking' : plan };
}

/* What this deployment offers the homepage's sections (home/home-sections.tsx): its own marks, read above. */
const OFFER: Offer = { accounts: ACCOUNTS_OFFERED, files: ACCOUNTS_OFFERED && FILES_OFFERED,
  premiumHref: ACCOUNT_PATHS.premium, createHref: ACCOUNT_PATHS.create, chatHref: CHAT_PATH,
  billingHref: SECTION_PATHS.subscription, spacesHref: SPACES_HREF };

/* The homepage, one customer journey: what Kalillac is and a way to start (the hero), the real message box with
   its examples, what Premium makes (genuine sample documents) and the three ways to use Kalillac, how it works,
   one plain privacy section, and a closing action. A deployment with files shows its sample documents as the
   hero's centrepiece; one without them has no document to show, so its hero is the statement alone. */
function HomePage() {
  const slotRef = useRef<HTMLDivElement>(null);
  const inputRef = useRef<HTMLTextAreaElement>(null);
  const startSession = useCallback(() => focusComposer(slotRef.current, inputRef.current), []);
  useCustomerCheck();
  const viewer = useViewer();
  // Reached by in-site navigation (not the page load), reading starts at the page's heading, as on every other page
  // (Phase 4C.3, audit AX-08). A fragment keeps its own target.
  const heroHeading = useRef<HTMLHeadingElement>(null);
  useEffect(() => {
    if (!firstRoute && !window.location.hash) heroHeading.current?.focus({ preventScroll: true });
  }, []);
  useEffect(() => {
    const id = window.location.hash.slice(1);
    if (!id) return;
    if (id === 'chat') { startSession(); return; }
    document.getElementById(id)?.scrollIntoView();
  }, [startSession]);
  return <div className="site-shell home-shell" data-showcase={OFFER.files ? 'documents' : 'statement'}><SkipToContent /><SiteHeader/><main id="main">
    <section className="hero" aria-labelledby="hero-title" data-testid="section-hero">
      <div className="hero-backdrop" aria-hidden="true">
        <svg className="hero-lines" viewBox="0 0 1440 640" preserveAspectRatio="xMidYMid slice" focusable="false">
          <path className="hero-line hero-line-1" d="M-40 690 C 300 640, 560 660, 860 560 S 1320 300, 1500 330"/>
          <path className="hero-line hero-line-2" d="M-40 740 C 340 690, 620 720, 920 610 S 1340 380, 1500 410"/>
          <path className="hero-line hero-line-3" d="M560 -40 C 760 160, 1040 120, 1500 40"/>
          <circle className="hero-node" cx="860" cy="560" r="3"/><circle className="hero-node" cx="1180" cy="330" r="2.5"/>
        </svg>
      </div>
      <div className="container-wide hero-stage">
        <div className="hero-copy">
          <span className="eyebrow eyebrow-on-dark">A private AI assistant</span>
          <h1 id="hero-title" ref={heroHeading} tabIndex={-1}>{OFFER.files
            ? <><span className="h1-phrase">Research. Write. Code.</span>{' '}<span className="h1-phrase">Create Documents.</span>{' '}</>
            : <><span className="h1-phrase">Research. Write.</span>{' '}<span className="h1-phrase">Code. Learn.</span>{' '}</>}
            <span className="h1-phrase h1-accent">All in One Place.</span></h1>
          <p className="hero-description">{OFFER.files
            ? 'Kalillac AI helps you get real work done with capable AI, current web research and professional documents, from quick answers to in-depth projects.'
            : 'Kalillac AI helps you work through difficult questions, draft and revise writing, explain and repair code, and research current information with sources.'}</p>
          <div className="hero-actions">
            <button type="button" className="primary-link hero-action" onClick={startSession} data-testid="button-start-session">Start a private session <ArrowRight size={18} aria-hidden="true"/></button>
            {ACCOUNTS_OFFERED && <>{viewer.kind === 'customer'
              ? <a href={SPACES_HREF} className="m-button m-button-outline hero-create" data-testid="link-spaces-hero"><Layers size={18} aria-hidden="true"/>Open My Spaces</a>
              : <Link href={ACCOUNT_PATHS.create} className="m-button m-button-outline hero-create" data-account-pending={viewer.kind === 'pending' || undefined} data-testid="link-create-account-hero"><UserRound size={18} aria-hidden="true"/>Create an account</Link>}</>}
          </div>
          <p className="hero-under-note"><span className="trust-item"><Zap size={16} aria-hidden="true"/> No account required</span><span className="trust-item"><Clock size={16} aria-hidden="true"/> Temporary chat</span><Link href="/privacy" className="note-link trust-item"><ShieldCheck size={16} aria-hidden="true"/> Clear provider disclosure</Link></p>
        </div>
        {OFFER.files && <div className="hero-visual"><DocumentStack/></div>}
      </div>
    </section>
    <section className="m-entry" id="product" aria-label="Start a conversation" data-testid="section-entry">
      <div className="container-wide"><HomeComposer slotRef={slotRef} inputRef={inputRef}/></div>
    </section>
    {ACCOUNTS_OFFERED && <PremiumSection offer={OFFER} viewer={viewer}/>}
    <HowItWorks offer={OFFER}/>
    <TrustSection offer={OFFER}/>
    <ClosingAction offer={OFFER} viewer={viewer}/>
  </main><SiteFooter appearance={false}/></div>;
}

type DocSectionProps = { id: string; title: string; children: ReactNode };
function DocSection({ id, title, children }: DocSectionProps) {
  return <section className="doc-section" id={id}><h2>{title}</h2>{children}</section>;
}

/* The section being read: the first one inside the band just below the
   sticky header. It stays on the last section seen while the reader is
   between two, so the marker never flickers off. */
function useCurrentSection(toc: [string, string][]) {
  const [current, setCurrent] = useState<string | null>(null);
  useEffect(() => {
    if (typeof IntersectionObserver !== 'function') return;
    const visible = new Set<string>();
    const observer = new IntersectionObserver(entries => {
      for (const entry of entries) {
        if (entry.isIntersecting) visible.add(entry.target.id);
        else visible.delete(entry.target.id);
      }
      const first = toc.find(([id]) => visible.has(id));
      if (first) setCurrent(first[0]);
    }, { rootMargin: '-96px 0px -55% 0px' });
    for (const [id] of toc) {
      const section = document.getElementById(id);
      if (section) observer.observe(section);
    }
    return () => observer.disconnect();
  }, [toc]);
  return current;
}

/* The first page of a page load keeps the browser's own initial focus. Reached later by in-site navigation (a header,
   footer or account link), Privacy and Terms place reading at their heading, as the account pages do (Phase 4C.3,
   audit AX-08). The Router marks the first route rendered once its children have run their effects. */
let firstRoute = true;

function DocLayout({ title, lede, children, toc, updated }: { title: string; lede: ReactNode; children: ReactNode; toc: [string, string][]; updated: string }) {
  const current = useCurrentSection(toc);
  useCustomerCheck();
  const heading = useRef<HTMLHeadingElement>(null);
  useEffect(() => {
    if (!firstRoute && !window.location.hash) heading.current?.focus({ preventScroll: true });
  }, []);
  return (
    <div className="site-shell">
      <SkipToContent />
      <SiteHeader />
      <main className="doc" id="main">
        <div className="doc-shell">
          <div className="doc-head">
            <Link href="/" className="doc-home" data-testid="link-doc-home">← Home</Link>
            <h1 className="doc-title" ref={heading} tabIndex={-1}>{title}</h1>
            {lede}
          </div>
          <nav className="doc-toc" aria-label="On this page"><h2>On this page</h2><ol>{toc.map(([id, label]) => <li key={id}><a href={`#${id}`} aria-current={current === id ? 'location' : undefined}>{label}</a></li>)}</ol></nav>
          <div className="doc-body">
            {children}
            <p className="doc-updated">{updated}</p>
          </div>
        </div>
      </main>
      <SiteFooter />
    </div>
  );
}

const privacyToc: [string, string][] = [
  ['overview', 'Information Kalillac processes'], ['account', 'Kalillac accounts'], ['spaces', 'Spaces'], ['support-requests', 'Support requests'], ['billing', 'Premium billing: Stripe'], ['not-persisted', 'What temporary chat does not save'], ['session-state', 'Temporary session state'], ['isolation', 'Session isolation'], ['browser', 'Browser storage'], ['visitor-cookie', 'Daily allowance cookie'], ['logging', 'Logging'], ['model-inference', 'Model inference: OpenAI'], ['tavily', 'Web search: Brave and Tavily'], ['infrastructure', 'Network infrastructure: Cloudflare'], ['cloudflare-security', 'Cloudflare security checks'], ['analytics', 'Analytics and performance measurement'], ['path', 'How a message moves'], ['security', 'Security'], ['age', 'Age'], ['retention', 'Retention in brief'], ['deletion', 'Closing your account'], ['choices', 'What you can do'], ['changes', 'Changes'], ['source', 'About this page'], ['contact', 'Contact'],
];

function PrivacyPage() {
  return <DocLayout title="Privacy" toc={privacyToc} updated="Last updated: December 9, 2026" lede={<><p className="doc-lede">This page describes how information is handled when you use Kalillac AI at <span className="mono">kalillac.ai</span>, including the chat application, Kalillac accounts and Kalillac Premium. Kalillac AI is operated by {COMPANY}, an Indiana limited liability company.</p><p className="doc-lede">Kalillac is an AI assistant for questions, research, writing, coding, learning, and answers that may use the current web. Temporary chat works without an account. If you have a Kalillac account, this page also describes what the account keeps. This page describes the service as it is designed now. It is not a promise that the service is anonymous, that data is never stored at any layer, or that the service will never change.</p></>}>
    <DocSection id="overview" title="Information Kalillac processes"><p>To answer a message, the application handles:</p><ul><li><strong>The message you type.</strong> Currently limited to 4,000 characters.</li><li><strong>Recent turns of the open conversation.</strong> The chat interface holds the current thread in page memory and sends recent turns with each request so the assistant has context.</li><li><strong>A session identifier.</strong> The server generates an opaque identifier and uses it as the key for a temporary session entry. The chat interface keeps that identifier in page memory. It is separate from any Kalillac account.</li><li><strong>Facts you explicitly ask Kalillac to remember during the session.</strong> Those facts are stored as short entries in that temporary session entry.</li><li><strong>Timestamps of recent web searches in the session.</strong> Used only to enforce the current limit of five searches per ten minutes.</li><li><strong>A daily allowance cookie, when the anonymous daily allowance is active.</strong> A random visitor value used only to apply the free daily limit, as described in <a href="#visitor-cookie">Daily allowance cookie</a>.</li><li><strong>Your account, when you are signed in.</strong> The account cookie tells the service which account a request belongs to, as described in <a href="#account">Kalillac accounts</a>.</li><li><strong>A Space’s instructions and saved conversation, when you chat in a Space.</strong> See <a href="#spaces">Spaces</a>.</li></ul><p>Temporary chat does not ask for your name, email address, phone number, or account details.{FILES_OFFERED ? <> A signed-in Kalillac Premium customer can attach supported files to a message and ask Kalillac to create documents. Those files are kept in that customer’s account, not in the temporary session. Each is available for 30 days, even when the conversation was temporary, and can be deleted sooner from the account’s My Files. Once its availability period has ended, a file is removed from storage by a scheduled cleanup, so it can remain stored for a time after it stops being available. When Kalillac works with a file, the relevant content of that file is sent to OpenAI.</> : ' The current service has no file upload and does not read documents from your device.'}</p><p>The systems that deliver the site, including the web server, the operating system, the hosting provider, and Cloudflare, also process ordinary request data such as IP address, date and time, and user agent.</p></DocSection>
    <DocSection id="account" title="Kalillac accounts"><p>If you have a Kalillac account, Kalillac’s application database keeps, for that account:</p><ul><li>your email address, used to sign in and for account emails</li><li>your password in hashed form, made with Argon2id. Kalillac does not store the password itself</li><li>when the account was created and last changed, and status flags the service uses to run it, such as whether it has been closed</li><li>a display name of up to 32 characters, and the preferences you save</li><li>your plan: Free or Premium</li><li>daily usage counts used to apply limits: chats, characters sent and received, and attempts to reach a provider</li><li>cost-control records for requests made with the account, which hold amounts and the account’s identifier and nothing else about the account</li></ul><h3>Account cookie</h3><p>While you are signed in, Kalillac uses a second strictly necessary first-party cookie, named <span className="mono">__Host-kalillac_account</span>. It holds a random sign-in token. The service sets it with HttpOnly, Secure and SameSite=Lax, and it lasts for a fixed period that the service sets. Kalillac’s database keeps a SHA-256 digest of the token, not the token itself, and does not record your IP address or browser user agent with the session.</p><h3>Account emails: Resend</h3><p>Where this service sends account emails, such as a password reset link and the confirmation sent after a password is reset, they are sent through Resend. Resend receives your email address and the content of that email, and handles it under its own policies. A password reset link works once and expires after 30 minutes.</p></DocSection>
    <DocSection id="spaces" title="Spaces"><p>Spaces may not be available to every account. When Spaces are available to your account, a Space saves its conversations to your account in Kalillac’s application database: the Space’s name and instructions, the title of each conversation, and the text of each completed exchange, both your message and Kalillac’s answer.</p><p>A saved conversation is kept until you delete it or its Space. Deleting removes it from Kalillac’s application database. That is not a promise about every copy, such as a backup.</p><p>When you chat in a Space, the Space’s instructions and the saved history of that conversation can be sent to OpenAI with your message, as described in <a href="#model-inference">Model inference: OpenAI</a>.</p></DocSection>
    <DocSection id="support-requests" title="Support requests"><p>Where this service accepts support requests, a request you send keeps its category, subject, message and status in Kalillac’s application database. It is linked to your account when you send it signed in, or carries the contact email you give when you are not. The operator may add internal notes to a request; they are not shown to you.</p></DocSection>
    <DocSection id="billing" title="Premium billing: Stripe"><p>Payments for Kalillac Premium are processed by Stripe. You enter your payment details on Stripe’s pages, not on Kalillac’s. Kalillac sends Stripe your account’s identifier, not your email address. Stripe handles what it receives under its own policies.</p><p>For billing, Kalillac’s application database keeps your account’s Stripe customer, subscription and price identifiers, the subscription’s status, whether it is set to end, and when its current period ends. It also keeps records of billing problems, such as disputes and refund requests, and the identifiers of the Stripe notifications it has processed. It does not keep your card number, payment amounts or invoices.</p><p>The <Link href="/premium-terms">Premium billing terms</Link> describe renewal, cancellation and refunds.</p></DocSection>
    <DocSection id="not-persisted" title="What temporary chat does not save"><p>Kalillac does not save temporary chats as persistent conversations in its own application database. For temporary chat, Kalillac’s own application does not:</p><ul><li>store chat history across visits</li><li>keep search results in a Kalillac database after using them to write an answer</li></ul><p>Conversations in a Space are different: they are saved to your account, as described in <a href="#spaces">Spaces</a>.</p><p>Those statements describe Kalillac’s own application. They do not mean that no copy, log, or metadata can exist anywhere else. OpenAI, Brave, Tavily, Cloudflare, DigitalOcean, Resend, and Stripe handle what they receive under their own policies.</p></DocSection>
    <DocSection id="session-state" title="Temporary session state"><p>Kalillac’s session state is an entry in the memory of the running application process. It is not written to a database.</p><p>The entry holds two things:</p><ol><li>memory facts from that session</li><li>timestamps of recent searches in that session</li></ol><p>The application keeps at most 200 session entries at once and at most 50 memory entries per session. When a new session arrives and the store is full, the oldest entry is removed.</p><h3>How this state ends</h3><ul><li>Refreshing or closing the page removes the browser’s access to that session. The chat interface does not keep the thread in saved browser storage, and a new page starts a new, empty session that cannot read the previous entry.</li><li>That does not promise immediate deletion of the server-memory entry. Active-session context may remain in server memory until eviction or service restart.</li><li>The chat’s <strong>End &amp; erase</strong> control ends a conversation on demand. It clears the conversation, the session identifier and any unsent draft from the page, and asks Kalillac to remove that session’s temporary server-memory entry. When that request reaches Kalillac, it removes the entry it holds for that session and asks any response still being prepared for it to stop. If the page cannot confirm this, it says so and offers to retry. Stopping is best effort: an AI or search provider may keep processing what it already received.</li><li>End &amp; erase does not retract information already sent to OpenAI, Brave or Tavily. It does not erase daily allowance records, account or billing records, or operational and security logs kept by Kalillac, Cloudflare or DigitalOcean, and it is not a secure wipe of server memory.</li><li>When the application process restarts, the in-memory store is gone, because it existed only in that process.</li></ul></DocSection>
    <DocSection id="isolation" title="Session isolation"><p>Each session is stored under its own identifier. A request looks up only the matching entry. There is no shared conversation buffer and no cross-session lookup, so one visitor’s memory entries are not read into another visitor’s context.</p><p>Capacity is shared. With a limit of 200 sessions, heavy traffic can evict older sessions sooner. That affects when state disappears, not who can read it.</p></DocSection>
    <DocSection id="browser" title="Browser storage"><p>The chat interface keeps the session identifier and the completed turns of the open conversation in page memory only. It does not write them to localStorage, sessionStorage, IndexedDB, cookies, or the page address.</p><p>When the anonymous daily allowance is active, Kalillac’s chat service also sets the <a href="#visitor-cookie">daily allowance cookie</a> described below. That cookie holds a random visitor value and none of your conversation. While you are signed in, the browser also holds the account cookie described in <a href="#account">Kalillac accounts</a>.</p><p>The homepage has its own message box and does not load the chat application. Typing there sends nothing. When you press Send, the homepage places that one message in an envelope in this browser tab’s sessionStorage and opens the chat application at <span className="mono">/app/</span>, which normally removes the envelope when it reads it and then sends the message as the first message of a new temporary session, under the same temporary session behavior described above. A message the chat application does not pick up within a few seconds is not sent automatically. In rare cases, when this browser’s storage fails or it cannot be confirmed which page has the message, the envelope may remain in that tab’s sessionStorage for the life of the tab, so that the message is neither lost nor sent twice. It is not saved to an account or sent anywhere because of this. So that the same message is not sent twice, the chat application also keeps a bounded list of recently used random identifiers in that tab’s sessionStorage. The list contains no prompt or message content and may remain in the tab after the message is sent. Your messages and Kalillac’s responses are not passed through the page address, cookies, localStorage, or messages between browser windows.</p><p>Where the service offers accounts, the homepage also places a record beside the envelope, in the same tab’s sessionStorage, of which account the homepage showed when you pressed Send: either no account, or a single-use tag that contains no email address or account identifier. The chat application reads it with the envelope and uses it only to check that the message goes to the same account.</p><p>If you choose a Light or Dark appearance, the site and the chat keep that choice in this browser’s localStorage as the single word “light” or “dark”, so that pages open in the appearance you chose. Choosing System removes it.</p><p>Kalillac’s own frontend uses your device’s fonts and does not include advertising code, browser analytics code, remote fonts, or third-party asset dependencies. Cloudflare may separately add the <a href="#cloudflare-security">security code described below</a> at its edge.</p></DocSection>
    <DocSection id="visitor-cookie" title="Daily allowance cookie"><p>The anonymous daily allowance is active in the current service.</p><p>When the anonymous daily allowance is active, Kalillac uses one strictly necessary first-party cookie, named <span className="mono">__Host-kalillac_visitor</span>, to apply the free allowance of 10 successful responses per browser per UTC day. It contains a random, opaque visitor value. It does not contain your messages, Kalillac’s responses, or the session identifier.</p><p>The chat service sets this cookie with HttpOnly, Secure, SameSite=Lax, Path=/ and no Domain attribute. It is sent only to the Kalillac host that set it and cannot be read by page scripts. Each anonymous chat response refreshes its 48-hour lifetime.</p><p>Kalillac does not store the raw visitor value in its PostgreSQL database. For each UTC day, the server derives a SHA-256 digest from the visitor value and date. The stored digest changes each UTC day and does not itself provide a stable identifier across days. The database also stores the reservation state and timestamps needed to enforce or refund the allowance.</p><p>The service is designed to retain the current and previous UTC day’s records and lazily prune older records during later anonymous traffic. Because pruning is lazy and best-effort, older records may remain longer when there is no anonymous traffic or cleanup cannot complete.</p><p>The allowance does not use an IP address, browser fingerprinting or account identity. Kalillac does not use this cookie for advertising, analytics or cross-site tracking.</p><p>Clearing or refusing this cookie causes the browser to receive a new visitor value and can reset its per-browser allowance.</p></DocSection>
    <DocSection id="logging" title="Logging"><p>The application writes operational output used to run and diagnose the service. Kalillac does not use that output as a conversation archive. This page does not claim that message content can never appear in server logs.</p><p>The web server, the operating system, Cloudflare, and the hosting provider can create their own request, operational, and security records, which can include data such as IP address, time, and user agent. Those records are governed by the policies of the systems and providers that create them.</p></DocSection>
    <DocSection id="model-inference" title="Model inference: OpenAI"><p>OpenAI may process requests sent for model inference. Kalillac does not run its model on the Kalillac server. The current production model setting is GPT-6 Luna. OpenAI is Kalillac’s only model provider, and there is no automatic fallback to another model or provider: if OpenAI cannot return a usable answer, the request ends with an error instead of being sent elsewhere.</p><p>Some requests never go to OpenAI. For example, deterministic arithmetic and some temporary session-memory requests are handled by Kalillac’s own code.</p><p>A request sent to OpenAI can include, as applicable:</p><ul><li>your current message</li><li>relevant recent turns</li><li>relevant temporary session-memory entries</li><li>the instructions Kalillac assembles for the request</li><li>retrieved web-search text, when the answer uses a search</li><li>in a Space, the Space’s instructions and the saved history of that conversation</li></ul><p>Kalillac does not attach your email address or account identifier to requests it sends to OpenAI.</p><p>Cloudflare Workers AI and Groq are not part of the current active model-provider path.</p><p>OpenAI handles what it receives under its own terms and policies, which Kalillac does not control: <a href="https://openai.com/policies/" target="_blank" rel="noopener noreferrer">OpenAI policies</a>.</p></DocSection>
    <DocSection id="tavily" title="Web search: Brave and Tavily"><p>When web search is used, relevant query text may be sent to Brave or Tavily, depending on which provider is used. Not every message uses web search. OpenAI generates model answers; neither search provider writes Kalillac's answers.</p><p>Brave Search is the primary web search provider. Tavily may provide a bounded fallback when Brave cannot provide usable evidence, or follow-up searches to clarify or verify insufficient evidence. Search fallback and verification do not change the model provider: OpenAI remains the only model provider. A search may fail or leave information unverified.</p><p>When a search runs:</p><ul><li>Kalillac builds the query from the current request. For a follow-up question, the query can also include the earlier topic needed to understand it. The query is limited to 400 characters.</li><li>Search providers return titles, links, and text snippets that Kalillac uses as evidence.</li><li>Kalillac uses the retrieved evidence for the response. When the model writes the answer, that evidence can be sent to OpenAI as described above.</li><li>Kalillac does not keep those results in a Kalillac database. In a Space, the answer written from them is saved with the conversation.</li><li>Each session is limited to five lookups in a ten-minute window; a bounded fallback or follow-up shares that lookup's session allowance.</li></ul><p>Brave and Tavily handle what they receive under their own terms and privacy policies, which Kalillac does not control. Their retention, logging, storage and training practices are not established by Kalillac's application design. Tavily's policy is available here: <a href="https://www.tavily.com/privacy" target="_blank" rel="noopener noreferrer">Tavily Privacy Policy</a>.</p></DocSection>
    <DocSection id="infrastructure" title="Network infrastructure: Cloudflare"><p>Cloudflare provides reverse proxy, CDN, security and DNS services for <span className="mono">kalillac.ai</span>. Cloudflare is not a Kalillac model provider.</p><p>Traffic to <span className="mono">kalillac.ai</span> passes through Cloudflare before reaching Kalillac’s server. Cloudflare terminates the browser-facing HTTPS connection and forwards the request to Kalillac’s origin over a separate encrypted connection. This means Cloudflare can process request content while proxying it, including chat requests, along with ordinary network information such as IP address, request headers, requested path, browser information, and time. Cloudflare handles what it receives under its own policies.</p><p>DigitalOcean hosts Kalillac’s origin server and handles traffic and system data under its own policies.</p><p>Kalillac does not control Cloudflare’s policies: <a href="https://www.cloudflare.com/privacypolicy/" target="_blank" rel="noopener noreferrer">Cloudflare Privacy Policy</a>.</p></DocSection>
    <DocSection id="cloudflare-security" title="Cloudflare security checks"><p>Cloudflare may add security code used to detect automated or abusive traffic. When those checks run, Cloudflare may set an HttpOnly <span className="mono">cf_clearance</span> cookie showing that the browser passed a security check. Kalillac does not use this cookie to store, reconstruct, or identify prompts, responses, or conversation history.</p></DocSection>
    <DocSection id="analytics" title="Analytics and performance measurement"><p>Cloudflare Web Analytics and Real User Measurements are disabled for <span className="mono">kalillac.ai</span>. Kalillac does not load Cloudflare’s browser RUM beacon or send prompts, responses, or conversation content to that beacon.</p><p>Cloudflare still produces traffic, operational, performance, and security information from requests handled at its edge. Those infrastructure records and aggregate statistics are separate from the disabled browser RUM beacon and are handled under Cloudflare’s own policies.</p></DocSection>
    <DocSection id="path" title="How a message moves"><p>The public site and the chat application are served from the same domain. A chat request passes through Cloudflare’s network to the Kalillac server, where the application decides how to handle it.</p><ul><li><strong>Handled by Kalillac.</strong> For example, deterministic arithmetic or some temporary session-memory requests, without OpenAI, Brave or Tavily.</li><li><strong>Model response.</strong> The request goes to OpenAI.</li><li><strong>Web search.</strong> Relevant query text goes to whichever search provider is used: Brave Search is primary, and Tavily may supply fallback or verification searches as described above. Retrieved evidence can go to OpenAI when the model writes the answer. The response can include source links.</li></ul></DocSection>
    <DocSection id="security" title="Security"><p>No online service can promise that it is completely secure, or that no person or provider could ever access a request, a log, or provider-side data. Do not put passwords, API keys, credentials, payment-card numbers, or other highly sensitive secrets in a message. Ordinary use of the chat does not require them.</p></DocSection>
    <DocSection id="age" title="Age"><p>Kalillac is for adults. You must be at least 18. The service is not directed to children. Kalillac does not knowingly seek information from anyone under 18. If it becomes aware that someone under 18 is using the service, it may block that access.</p><p>Use of the service is a representation that you are at least 18. Kalillac does not run a separate age-verification process.</p></DocSection>
    <DocSection id="retention" title="Retention in brief"><table><thead><tr><th>Information</th><th>Where it lives now</th><th>When it ends</th></tr></thead><tbody><tr><td>Open conversation in the chat interface</td><td>Browser page memory</td><td>The browser loses access on refresh, closing the page, or leaving it. End &amp; erase clears it from the page</td></tr><tr><td>Session identifier</td><td>Page memory, as the key for the server entry</td><td>Same as that page session</td></tr><tr><td>Memory facts and search timestamps</td><td>Server memory, up to 200 sessions and 50 facts</td><td>End &amp; erase, eviction or service restart. Refreshing or closing the page does not promise immediate deletion</td></tr><tr><td>Temporary chats</td><td>Not saved as persistent conversations in Kalillac’s application database</td><td>Not kept as chat history</td></tr><tr><td>Daily allowance cookie, when the anonymous daily allowance is active</td><td>Your browser</td><td>48 hours after the last anonymous chat response that refreshed it, or when you clear it</td></tr><tr><td>Daily allowance records: a per-day digest, reservation state and timestamps</td><td>Kalillac’s application database</td><td>Designed to keep the current and previous UTC day. Older records are pruned lazily during later anonymous traffic and may remain longer</td></tr><tr><td>Account details: email address, password hash, display name, preferences, plan and status</td><td>Kalillac’s application database</td><td>Kept while the account exists. A deletion request closes the account but does not erase them automatically</td></tr><tr><td>Sign-in sessions</td><td>The account cookie in your browser, and a digest of its token in Kalillac’s application database</td><td>The cookie expires after the fixed period the service sets. Session records are not removed automatically</td></tr><tr><td>Password reset links</td><td>A digest of the link’s token in Kalillac’s application database</td><td>The link works once and expires after 30 minutes. The record is not removed automatically</td></tr><tr><td>Daily usage counts for an account</td><td>Kalillac’s application database</td><td>Not removed automatically. An operator can remove counts that are at least 8 days old</td></tr><tr><td>Spaces: names, instructions and saved conversations</td><td>Kalillac’s application database, under your account</td><td>When you delete the conversation or its Space. A deletion request for the account does not erase them automatically</td></tr><tr><td>Support requests</td><td>Kalillac’s application database</td><td>Not removed automatically</td></tr><tr><td>Billing records: Stripe identifiers, subscription status, billing problems and processed Stripe notifications</td><td>Kalillac’s application database</td><td>Not removed automatically</td></tr><tr><td>OpenAI</td><td>OpenAI’s systems</td><td>OpenAI’s policies</td></tr><tr><td>Brave or Tavily, when used for search</td><td>The search provider's systems</td><td>That provider's policies</td></tr><tr><td>Resend, for account emails, and Stripe, for payments</td><td>Those providers’ systems</td><td>Their policies</td></tr><tr><td>Cloudflare and DigitalOcean hosting records</td><td>Those providers</td><td>Their policies</td></tr></tbody></table><p>A deletion request closes an account but does not yet erase its data automatically, as described in <a href="#deletion">Closing your account</a>. That is not a claim that no record exists at a provider, or that Kalillac can find and erase every infrastructure record on request.</p></DocSection>
    <DocSection id="deletion" title="Closing your account"><p>If your account’s Privacy &amp; data section offers it, you can request deletion of the account there, confirming with your password. A deletion request closes the account immediately: every session of the account ends, sign-in to it closes, and the request cannot be undone.</p><p>Kalillac does not yet erase an account’s data automatically after a deletion request. To ask for erasure, email contact@arogetech.com. Erasure requests are handled manually.</p><p>While a Kalillac Premium subscription can still charge, a deletion request is refused. Cancel Premium first; once the subscription is set to end or has ended, you can request deletion. The <Link href="/premium-terms">Premium billing terms</Link> describe cancellation.</p><p>Closing an account does not retract information already sent to OpenAI, Brave, Tavily, Resend or Stripe.</p></DocSection>
    <DocSection id="choices" title="What you can do"><p>You choose what to type. Do not submit information you cannot allow OpenAI, Brave, Tavily, Cloudflare, or DigitalOcean to process. You can avoid questions that need web search if you do not want query text sent to Brave or Tavily. Temporary chat does not ask for an email address. If you have a Kalillac account, you can change its display name and preferences in your account settings, and ask to close it as described in <a href="#deletion">Closing your account</a>.</p><p>When the anonymous daily allowance is active, you can clear or block its cookie in your browser. Doing so can reset your browser’s daily allowance.</p><p>You can use End &amp; erase in the chat to end a conversation and have Kalillac remove its temporary session memory for it. <a href="#session-state">Temporary session state</a> explains what it does not erase.</p></DocSection>
    <DocSection id="changes" title="Changes"><p>Kalillac is under active development. Models, providers, limits, session settings, and the features offered to accounts are operational choices, not permanent commitments.</p><p>If message handling changes in a way that matters, this page will be updated to describe the new behavior.</p></DocSection>
    <DocSection id="source" title="About this page"><p>Statements about Kalillac’s own application describe its source code and design. Statements about OpenAI, Brave, Tavily, Cloudflare, Resend, and Stripe are limited to what Kalillac sends them; their own policies govern what they do with it. This page is an operator description. It is not an independent privacy or security audit.</p></DocSection>
    <DocSection id="contact" title="Contact"><p>Questions and corrections can be sent to Kalillac AI at <a href="mailto:contact@arogetech.com" data-testid="link-privacy-contact">contact@arogetech.com</a>.</p></DocSection>
  </DocLayout>;
}

const termsToc: [string, string][] = [
  ['service', 'The service'], ['age', 'Who may use it'], ['support', 'Accounts and Kalillac Premium'], ['ai-limitations', 'AI responses'], ['responsibilities', 'Your responsibilities'], ['user-actions', 'Your searches and later actions'], ['boundaries', 'Acceptable use'], ['privacy', 'Privacy and other companies'], ['content', 'Prompts and output'], ['intellectual-property', 'Kalillac intellectual property'], ['availability', 'Availability and access'], ['warranties', 'Disclaimers and liability'], ['law', 'Governing law'], ['changes', 'Changes to these Terms'], ['contact', 'Contact'],
];

function TermsPage() {
  return <DocLayout title="Terms of Use" toc={termsToc} updated="Last updated: December 9, 2026" lede={<><p className="doc-lede">These Terms govern use of Kalillac AI, the service at <span className="mono">kalillac.ai</span>. Kalillac is an AI assistant for questions, research, writing, coding, learning, and answers that may use the current web. Kalillac AI is operated by {COMPANY}, an Indiana limited liability company.</p><p className="doc-lede">Temporary chat is free and does not require an account. Kalillac Premium is a paid subscription for Kalillac accounts. The service is only for adults age 18 and older. By using Kalillac, you agree to these Terms. If you do not agree, do not use the service.</p></>}>
    <DocSection id="service" title="The service"><p>Some requests are handled by Kalillac’s own code. OpenAI may process requests sent for model inference. When web search is used, relevant query text may be sent to Brave or Tavily, depending on which provider is used. Brave is primary; Tavily can supply the single bounded fallback or native evidence follow-up described on the Privacy page. Retrieved evidence can be supplied to OpenAI for the answer. OpenAI remains the only generation-model provider, with no automatic alternate generation model. Cloudflare provides reverse proxy, CDN, security and DNS services for the site. Cloudflare Workers AI and Groq are not part of the current active model-provider path. Stripe processes payments for Kalillac Premium, and Resend sends account emails. Current data handling is described on the <Link href="/privacy">Privacy page</Link>.</p><p>The service is under active development. Features, models, providers, limits, routing, and the interface may change. No particular model, provider, search capability, limit, or screen is guaranteed to remain available.</p></DocSection>
    <DocSection id="age" title="Who may use it"><p>You must be at least <strong>18 years old</strong>. Kalillac is not directed to children or minors. If you are under 18, do not use it.</p><p>By using Kalillac, you represent that you are at least 18. Kalillac may restrict access if it becomes aware that someone under 18 is using the service. These Terms rely on your representation. They do not describe a separate age-verification process.</p></DocSection>
    <DocSection id="support" title="Accounts and Kalillac Premium"><p>Without an account, the free allowance is 10 successful responses per browser per UTC day. The service uses the host-only <span className="mono">__Host-kalillac_visitor</span> cookie and PostgreSQL usage records containing a daily SHA-256 digest, reservation state and timestamps, rather than the raw visitor value or persistent conversation history. See the <Link href="/privacy#visitor-cookie">Privacy page’s daily allowance disclosure</Link> for cookie settings and retention.</p><p>If you have a Kalillac account, these Terms apply to your use of it, and the <Link href="/privacy#account">Privacy page</Link> describes what it keeps.</p><p>Kalillac Premium is a paid subscription for Kalillac accounts that renews automatically. Its price, renewal, cancellation, failed payments, refunds and disputes are set out in the <Link href="/premium-terms">Premium billing terms</Link>. For Premium, where those terms differ from these Terms, the Premium billing terms apply.</p><p>A voluntary <a href="https://buymeacoffee.com/kalillactv7" target="_blank" rel="noopener noreferrer">Buy Me a Coffee</a> link is available if you want to support development and infrastructure. That payment is not a subscription. By itself, it does not buy priority access, guaranteed uptime, ownership, extra features, or a permanent right to use the service.</p></DocSection>
    <DocSection id="ai-limitations" title="AI responses"><p>Responses can be inaccurate, incomplete, outdated, or misleading, including when they sound confident. Kalillac may misunderstand context, reason incorrectly, or cite material that still needs to be checked.</p><p>You decide whether to rely on a response. Verify information before you act on it, especially where a mistake could affect health, legal rights, money, safety, work, education, or another important decision.</p><p>Kalillac can discuss legal, medical, financial, technical, and other professional subjects. The responses are informational. Use of the service does not create an attorney-client, doctor-patient, fiduciary, therapist-client, or other professional relationship with Kalillac AI.</p><p>Where professional judgment matters, treat Kalillac as one source of information, not as a substitute for a qualified professional who can evaluate your situation.</p></DocSection>
    <DocSection id="responsibilities" title="Your responsibilities"><p>You control what you ask and what you do with the answer. You are responsible for your prompts, searches, and instructions, and for decisions, downloads, purchases, installations, communications, transactions, and other actions you take as a result of using the service.</p><p>You are responsible for:</p><ul><li>the content you submit</li><li>judging whether a response is accurate, lawful, safe, and suitable before you use it</li><li>how you use, share, publish, run, install, or otherwise rely on generated material</li><li>complying with laws, contracts, licenses, and other duties that apply to you</li><li>respecting other people’s rights, privacy, property, accounts, credentials, and systems</li><li>checking information when an error could have real consequences</li></ul><p>Do not submit passwords, credentials, API keys, financial account numbers, or other highly sensitive information the request does not require, or information you cannot allow OpenAI, Brave, Tavily, Cloudflare, or DigitalOcean to process.</p></DocSection>
    <DocSection id="user-actions" title="Your searches and later actions"><p>Kalillac provides information. It does not control what you search, ask, investigate, open, download, install, buy, publish, execute, send, or do after a response.</p><p>You are responsible for whether you act, and for the consequences. That includes consequences involving other websites, software, services, accounts, transactions, devices, files, people, or systems you choose to interact with.</p><p>Kalillac AI does not authorize, direct, endorse, or take responsibility for your independent conduct merely because the service discussed a subject, returned information, linked a source, or generated related text.</p><p>To the fullest extent permitted by law, you assume the risk of actions you independently choose to take based on, or after, using Kalillac. This section does not remove a responsibility the law does not allow to be removed.</p><div className="doc-callout doc-callout-amber">A response is information. It is not permission to interfere with another person’s rights, property, privacy, accounts, credentials, or computer systems.</div></DocSection>
    <DocSection id="boundaries" title="Acceptable use"><p>Kalillac is meant to engage with difficult, controversial, and technically sensitive subjects. A subject is not forbidden merely because it is uncomfortable, or because someone else’s terms of service, game rules, or competition rules would restrict it. Those outside rules do not automatically become Kalillac’s rules.</p><p>Kalillac may refuse or narrow a request when the output would materially help cause serious real-world harm to a person, or to that person’s property, finances, privacy, credentials, or computer systems, or when providing it would conflict with law or with a binding requirement on the service.</p><p>If only part of a request has that problem, the intended behavior is to limit that part and continue with the rest, rather than refuse the whole conversation. That is the intended design. It is not a warranty that every answer will be divided perfectly.</p><p>You may not use Kalillac to intentionally facilitate serious harm, including fraud, credential theft, exploitation of children, destructive compromise of systems you do not control and are not authorized to test, or planning real-world violence.</p></DocSection>
    <DocSection id="privacy" title="Privacy and other companies"><p>OpenAI is the only model provider, with GPT-6 Luna as the current production model setting and no automatic model-provider fallback. Brave Search is primary for web search; Tavily may provide fallback or verification. Cloudflare provides the reverse proxy, CDN, security and DNS services, and DigitalOcean hosts the origin server. Stripe processes payments for Kalillac Premium, and Resend sends account emails, such as password reset links.</p><p>The <Link href="/privacy">Privacy page</Link> describes messages, session state, accounts, logging, and providers. OpenAI, Brave, Tavily, Cloudflare, DigitalOcean, Stripe, and Resend operate under their own terms. Kalillac does not control them and does not promise anything on their behalf.</p></DocSection>
    <DocSection id="content" title="Prompts and output"><p>As between you and Kalillac, Kalillac does not claim ownership of the text you submit. You give Kalillac the limited permission required to store and process that content to provide the service as the Privacy page describes: to respond to it and, for content you save in a Space, to keep it in your account and use it in that Space.</p><p>Kalillac does not promise that output is unique, copyrightable, accurate, non-infringing, or suitable for commercial use. Other people may receive similar or identical output. Rights in AI-generated material depend on the law, the source material, and third-party terms.</p><p>You are responsible for having the rights you need before you publish, sell, distribute, or otherwise rely on generated material.</p></DocSection>
    <DocSection id="intellectual-property" title="Kalillac intellectual property"><p>Unless stated otherwise, rights to the Kalillac name, branding, logo, original site design, original written content, and proprietary application code are reserved or used with permission.</p><p>Open-source libraries, third-party models, third-party services, trademarks, and other third-party materials stay under their own licenses and owners.</p><p>These Terms do not transfer Kalillac’s branding, private source code, credentials, system configuration, or other proprietary materials.</p></DocSection>
    <DocSection id="availability" title="Availability and access"><p>Kalillac may be unavailable, slow, rate-limited, changed, suspended, or discontinued. Advance notice is not guaranteed.</p><p>Kalillac may limit or block access when reasonably necessary to protect the service, respond to abuse, meet a legal duty, keep the system stable, or enforce these Terms. Where you have a Kalillac account, that can include suspending or closing the account.</p><p>You can ask to close your own account as the <Link href="/privacy#deletion">Privacy page</Link> describes. While a Kalillac Premium subscription can still charge, cancel it first.</p></DocSection>
    <DocSection id="warranties" title="Disclaimers and liability"><p>To the fullest extent permitted by law, Kalillac is provided “as is” and “as available,” without warranties that it will be uninterrupted, error-free, secure, accurate, current, complete, or fit for a particular purpose.</p><p>You are responsible for evaluating information before you rely on it, and for what you independently choose to do. Kalillac AI is not responsible for losses, penalties, bans, account actions, damages, injuries, disputes, security incidents, legal or financial consequences, data loss, or other outcomes caused by your own conduct, or by your decision to follow, run, publish, install, buy, transmit, or otherwise act on generated information, except where the law imposes a responsibility that cannot be disclaimed.</p><p>To the fullest extent permitted by law, Kalillac AI is not liable for indirect, incidental, special, consequential, exemplary, or similar losses arising from use of the service, inability to use it, reliance on it, interactions with third-party sites, services, software, or content, or actions taken independently after using Kalillac.</p><p>These Terms do not exclude or limit liability that cannot lawfully be excluded or limited. Mandatory consumer rights still apply where they apply.</p></DocSection>
    <DocSection id="law" title="Governing law"><p>These Terms are governed by the laws of the State of Indiana, without regard to conflict-of-law rules, subject to applicable mandatory consumer protection laws and to federal law where it applies.</p><p>These Terms do not waive a right that applicable law does not allow you to waive.</p></DocSection>
    <DocSection id="changes" title="Changes to these Terms"><p>Kalillac may update these Terms. The new version will be posted here with a revised date.</p><p>A material change should be stated openly. A material change in privacy or data handling should also be reflected on the Privacy page, so the public description matches the service that is running.</p><p>Continued use after updated Terms are posted means those Terms apply to later use, subject to applicable law.</p></DocSection>
    <DocSection id="contact" title="Contact"><p>Questions about these Terms can be sent to Kalillac AI at <a href="mailto:contact@arogetech.com" data-testid="link-terms-contact">contact@arogetech.com</a>.</p></DocSection>
  </DocLayout>;
}

/* Kalillac AI Premium's billing, cancellation and refund terms, as the owner approved them on 2026-12-09
   (tmp/staging-execution-20261206/production-preparation/PREMIUM-BILLING-POLICY.md), adjusted only where the draft
   described something this release does not do: receipts come from Stripe (Kalillac sends no billing email), the
   account page cancels through the billing portal it links to, and a deletion request is refused while the
   subscription can still charge. */
const premiumTermsToc: [string, string][] = [
  ['plan', 'Plan and price'], ['renewal', 'Automatic renewal'], ['cancelling', 'Cancelling'], ['failed-payments', 'Failed payments and the 7-day grace period'], ['refunds', 'Refunds'], ['disputes', 'Disputes'], ['contact', 'Contact'],
];

function PremiumTermsPage() {
  return <DocLayout title="Premium billing terms" toc={premiumTermsToc} updated="Effective: December 9, 2026" lede={<><p className="doc-lede">These terms apply to Kalillac AI Premium. They add to the Kalillac AI <Link href="/terms">Terms of Use</Link>; for Premium, where the two differ, these terms apply. Nothing here limits a right you have under consumer protection law that cannot be waived.</p></>}>
    <DocSection id="plan" title="Plan and price"><ul><li>Premium costs <strong>$14.99 USD a month</strong>. The price shown at checkout is the amount charged.</li><li>Premium is offered to customers in the <strong>United States</strong> who are at least 18 years old and have a Kalillac account.</li><li>Payments are processed by Stripe. Kalillac does not receive or store your full card number.</li><li>Premium has usage limits too. During periods of high demand, Premium requests may be temporarily limited.</li></ul></DocSection>
    <DocSection id="renewal" title="Automatic renewal"><ul><li>Your subscription <strong>renews automatically every month</strong> on the day you subscribed. Your payment method is charged $14.99 each month until you cancel.</li><li>Any receipt for a payment comes from Stripe, the payment processor, not from Kalillac.</li><li>If the price changes, we will email you at least 30 days before the new price applies to you. You can cancel before then.</li></ul></DocSection>
    <DocSection id="cancelling" title="Cancelling"><ul><li>You can cancel at any time in the billing portal that Manage billing opens, in the Plan &amp; billing section of your account page.</li><li>Cancellation takes effect at the <strong>end of your current paid month</strong>. You keep Premium until then and you are not charged again.</li><li>You can undo a cancellation before that date.</li><li>To delete your account, cancel your subscription first: a deletion request is refused while the subscription can still charge. Once it is set to end, you can request deletion. Deleting your account ends Premium immediately; see <a href="#refunds">Refunds</a> for the rest of that month.</li></ul></DocSection>
    <DocSection id="failed-payments" title="Failed payments and the 7-day grace period"><ul><li>If a renewal payment fails, it is retried. You can update your payment method in the billing portal.</li><li>Premium stays available for <strong>7 days after the end of your paid month</strong> while the payment is outstanding.</li><li>If no payment succeeds within those 7 days, your account moves to the Free plan. Premium returns when a payment succeeds or you subscribe again.</li></ul></DocSection>
    <DocSection id="refunds" title="Refunds"><ul><li>Payments are not refundable for partly used months, except:<ul><li><strong>duplicate charges or charges made in error</strong>, which we refund in full;</li><li><strong>a charge made after you cancelled</strong> or after you asked us to delete your account, which we refund;</li><li>where the law requires a refund.</li></ul></li><li>We consider other requests individually, for example after a long service outage.</li><li>To ask for a refund, email <strong>contact@arogetech.com</strong> within 30 days of the charge. Give your account email and the date of the charge.</li><li>Refunds go back to the original payment method. They can take 5 to 10 business days to appear.</li><li>A refund does not cancel your subscription by itself. Cancel it, or ask us to cancel it, to stop future charges.</li></ul></DocSection>
    <DocSection id="disputes" title="Disputes"><ul><li>Please contact us first at <strong>contact@arogetech.com</strong>: we can usually fix a billing problem faster than a dispute can.</li><li>You keep your right to dispute a charge with your card issuer. If you do, we answer through Stripe with the relevant billing records.</li><li>A dispute does not cancel your subscription. Cancel it separately to stop future charges.</li><li>We may limit an account that uses disputes to obtain Premium without paying for it.</li></ul></DocSection>
    <DocSection id="contact" title="Contact"><p>Questions about billing can be sent to Kalillac AI at <a href="mailto:contact@arogetech.com" data-testid="link-premium-terms-contact">contact@arogetech.com</a>.</p></DocSection>
  </DocLayout>;
}

function FramedNotice() {
  return <main className="not-found"><p>This page cannot be displayed inside another page.</p></main>;
}

/* Every page's bypass control (the account pages', and since Phase 4C.3 refinement (AX-08) the homepage's, Privacy's and
   Terms'): the first stop on the page, shown when focused. It moves focus to the page's main content without changing
   the address (a fragment would reach the recovery and verification pages' link handling, and the homepage's sections). */
function SkipToContent() {
  return (
    <a className="skip-link" href="#main" data-testid="link-skip-to-content" onClick={(event) => {
      const main = document.getElementById('main');
      if (!main) return;
      event.preventDefault();
      if (!main.hasAttribute('tabindex')) main.setAttribute('tabindex', '-1');
      main.focus();
    }}>Skip to main content</a>
  );
}

function AccountShell() {
  return (
    <div className="site-shell account-shell">
      <SkipToContent />
      <SiteHeader />
      <Suspense fallback={<main className="account-loading" aria-busy="true" style={{ minHeight: '60vh' }} />}>
        <AccountPages />
      </Suspense>
      <SiteFooter />
    </div>
  );
}

function Router() {
  const [location] = useLocation();
  const isAccount = isAccountPath(location);
  useEffect(() => {
    if (isAccount) updateAccountMetadata(location);
    else updatePublicMetadata(location);
  }, [location, isAccount]);

  const isHome = location === '/';
  useEffect(() => { firstRoute = false; }, []);

  return (
    <ErrorBoundary resetKey={location}>
      {isHome ? <HomePage /> : isAccount ? <AccountShell /> : (
        <Switch>
          <Route path="/privacy" component={PrivacyPage} />
          <Route path="/terms" component={TermsPage} />
          <Route path="/premium-terms" component={PremiumTermsPage} />
          <Route component={NotFound} />
        </Switch>
      )}
    </ErrorBoundary>
  );
}

/* Every in-app navigation (<Link> and navigate()) passes through here. The new
   page starts at its top, or at its #fragment target when the link has one,
   instead of inheriting the previous page's scroll position. The jump is
   immediate: an inline scroll-behavior briefly overrides the site's smooth
   scrolling (not the newer 'instant' value, which older browsers reject). Browser
   Back/Forward does not pass through here, so its scroll restoration is kept. */
const jumpTo = (scroll: () => void) => {
  const root = document.documentElement;
  const previous = root.style.scrollBehavior;
  root.style.scrollBehavior = 'auto';
  // Read it back so the browser applies the override before scrolling;
  // otherwise it scrolls with the stale (smooth) computed value.
  void getComputedStyle(root).scrollBehavior;
  scroll();
  root.style.scrollBehavior = previous;
};

const startNavigationAtTop: AroundNavHandler = (navigate, to, options) => {
  navigate(to, options);
  const fragment = to.includes('#') ? decodeURIComponent(to.slice(to.indexOf('#') + 1)) : '';
  if (!fragment) {
    jumpTo(() => window.scrollTo(0, 0));
    return;
  }
  // The target section belongs to the page being rendered; scroll once it exists.
  requestAnimationFrame(() => {
    const target = document.getElementById(fragment);
    jumpTo(() => (target ? target.scrollIntoView() : window.scrollTo(0, 0)));
  });
};

function App() {
  if (IS_FRAMED) return <FramedNotice />;
  return <WouterRouter aroundNav={startNavigationAtTop}><Router /></WouterRouter>;
}

export default App;
