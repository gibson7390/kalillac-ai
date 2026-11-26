/* Account route identity: paths, titles and descriptions. Shared by the client
   (route metadata) and the build (the flat account.html entry). Account pages
   are never indexed, and their canonical URL is the bare path: no fragment,
   query, email or credential ever enters metadata. */
import { PUBLIC_ORIGIN } from '../public-identity';

export const ACCOUNT_PATHS = {
  overview: '/account',
  signIn: '/account/sign-in',
  create: '/account/create',
  createConfirm: '/account/create/confirm',
  recovery: '/account/recovery',
  recoveryConfirm: '/account/recovery/confirm',
  verify: '/account/verify',
  premium: '/account/premium',
} as const;

/* The dashboard's sections (Phase 4C.3): each has its own address, so Back, Forward, reload and a bookmark return to
   it. The overview is the bare /account. Plan & billing keeps /account/billing, the address earlier staging documents
   gave as Stripe's return. Addresses carry no account detail. */
export const SECTION_PATHS = {
  overview: ACCOUNT_PATHS.overview,
  personalization: '/account/personalization',
  files: '/account/files',
  subscription: '/account/billing',
  privacy: '/account/privacy',
  security: '/account/security',
} as const;

export type SectionId = keyof typeof SECTION_PATHS;

export function sectionAt(path: string): SectionId | null {
  const found = (Object.keys(SECTION_PATHS) as SectionId[]).find((id) => SECTION_PATHS[id] === path);
  return found ?? null;
}

export const ACCOUNT_ROBOTS = 'noindex, nofollow';

export const ACCOUNT_PAGES: Record<string, { title: string; description: string }> = {
  [ACCOUNT_PATHS.overview]: {
    title: 'Your account — Kalillac AI',
    description: 'Your Kalillac AI account: sign-in email, plan and billing.',
  },
  [ACCOUNT_PATHS.signIn]: {
    title: 'Sign in — Kalillac AI',
    description: 'Sign in to your Kalillac AI account. An account is optional.',
  },
  [ACCOUNT_PATHS.create]: {
    title: 'Create an account — Kalillac AI',
    description: 'Create an optional Kalillac AI account for plan access.',
  },
  [ACCOUNT_PATHS.createConfirm]: {
    title: 'Finish creating your account — Kalillac AI',
    description: 'Choose a password to finish creating your optional Kalillac AI account.',
  },
  [ACCOUNT_PATHS.recovery]: {
    title: 'Reset your password — Kalillac AI',
    description: 'Request a link to reset your Kalillac AI account password.',
  },
  [ACCOUNT_PATHS.recoveryConfirm]: {
    title: 'Choose a new password — Kalillac AI',
    description: 'Choose a new password for your Kalillac AI account.',
  },
  [ACCOUNT_PATHS.verify]: {
    title: 'Verify your email — Kalillac AI',
    description: 'Confirm the email address on your Kalillac AI account.',
  },
  [ACCOUNT_PATHS.premium]: {
    title: 'Kalillac Premium — Kalillac AI',
    description: 'What Kalillac Premium, the paid membership, includes and how it compares with the Free plan.',
  },
  '/account/personalization': {
    title: 'Personalization — Your account — Kalillac AI',
    description: 'How Kalillac greets you and how it looks in this browser.',
  },
  '/account/files': {
    title: 'My Files — Your account — Kalillac AI',
    description: 'The files stored in your Kalillac AI account.',
  },
  '/account/billing': {
    title: 'Plan & billing — Your account — Kalillac AI',
    description: 'Your Kalillac AI plan, membership and billing.',
  },
  '/account/privacy': {
    title: 'Privacy & data — Your account — Kalillac AI',
    description: 'What you can manage about the information in your Kalillac AI account.',
  },
  '/account/security': {
    title: 'Security — Your account — Kalillac AI',
    description: 'Sign-in and security settings for your Kalillac AI account.',
  },
};

/* Where sign-in leads: the address the customer was trying to reach when signing in was required (only the chat
   or an account page, never another site or the sign-in page itself), otherwise the chat. */
export const CHAT_PATH = '/app/';
const NEXT_PATH = /^\/(?:app\/(?:\?[A-Za-z0-9=&%_.-]{0,300})?|account(?:\/[a-z-]{1,40}){0,2}(?:\?[A-Za-z0-9=&_.-]{0,300})?)$/;

const NEXT_QUERY = /^\?next=([A-Za-z0-9%._-]{1,600})$/;

export function signInDestination(search: string): string {
  // Exactly ?next=<one encoded address>; anything else is the chat.
  const found = NEXT_QUERY.exec(search);
  let next: string | null = null;
  try { next = found ? decodeURIComponent(found[1]) : null; } catch { next = null; }
  if (!next || !NEXT_PATH.test(next)) return CHAT_PATH;
  const path = next.split('?')[0];
  if (path === ACCOUNT_PATHS.signIn || path.startsWith(ACCOUNT_PATHS.create) || path.startsWith(ACCOUNT_PATHS.recovery)) {
    return CHAT_PATH;
  }
  return next;
}

/* The sign-in address that brings the customer back to `path` afterwards. */
export function signInFor(path: string): string {
  return `${ACCOUNT_PATHS.signIn}?next=${encodeURIComponent(path)}`;
}

export function isAccountPath(path: string): boolean {
  return path === ACCOUNT_PATHS.overview || path.startsWith(ACCOUNT_PATHS.overview + '/');
}

export function accountPage(path: string) {
  const page = ACCOUNT_PAGES[path] ?? ACCOUNT_PAGES[ACCOUNT_PATHS.overview];
  const known = path in ACCOUNT_PAGES;
  return { ...page, url: PUBLIC_ORIGIN + (known ? path : ACCOUNT_PATHS.overview) };
}

export function updateAccountMetadata(path: string) {
  const page = accountPage(path);
  document.title = page.title;
  document.querySelector<HTMLLinkElement>('link[rel="canonical"]')?.setAttribute('href', page.url);
  for (const [selector, value] of [
    ['meta[name="robots"]', ACCOUNT_ROBOTS],
    ['meta[property="og:url"]', page.url],
    ['meta[name="description"]', page.description],
    ['meta[property="og:title"]', page.title],
    ['meta[property="og:description"]', page.description],
    ['meta[name="twitter:title"]', page.title],
    ['meta[name="twitter:description"]', page.description],
  ]) document.querySelector(selector)?.setAttribute('content', value);
}
