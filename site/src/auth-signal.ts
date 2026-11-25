/* A sign-in or sign-out in one window reaches this browser's other windows (Phase 4C.2 final correction).

   When this page has just signed in or out (the server confirmed it, so the cookie has already changed), it sends
   one generic word, "auth-changed", on a same-origin BroadcastChannel. The word says only that something changed:
   no name, email address, account or session id, credential, conversation, Space, file or plan. It is never stored,
   and it never establishes or grants anything: a window that hears it forgets what it showed about the account at
   once, drops every answer still on its way, and asks the server again; only the server's answer decides who is
   signed in and what is shown. A window never repeats what it hears (no loops); a burst of notices makes it ask once
   (the re-check waits for a short quiet moment). Anything other than the exact word is ignored.

   A browser without BroadcastChannel sends and hears nothing; every window still asks the server on load, on a
   return to the page and as before. The chat (frontend/app.js) speaks the same word on the same channel. */
const CHANNEL_NAME = 'kalillac-account';
const AUTH_CHANGED = 'auth-changed';
const RECHECK_AFTER_MS = 120;

let channel: BroadcastChannel | null = null;
try {
  channel = typeof BroadcastChannel === 'function' ? new BroadcastChannel(CHANNEL_NAME) : null;
} catch {
  channel = null;
}

type Listener = { invalidate: () => void; recheck: () => void };
const listeners = new Set<Listener>();
let recheckTimer: ReturnType<typeof setTimeout> | null = null;

function heard(event: MessageEvent) {
  if (event.data !== AUTH_CHANGED) return;
  listeners.forEach((listener) => listener.invalidate());
  if (recheckTimer !== null) clearTimeout(recheckTimer);
  recheckTimer = setTimeout(() => {
    recheckTimer = null;
    listeners.forEach((listener) => listener.recheck());
  }, RECHECK_AFTER_MS);
}

channel?.addEventListener('message', heard);

/* After a confirmed sign-in, sign-out, sign-out everywhere or deletion request: tell the other windows. */
export function announceAuthChange() {
  try {
    channel?.postMessage(AUTH_CHANGED);
  } catch {
    /* A closed or unavailable channel: the other windows will ask on their own next check. */
  }
}

/* invalidate: at once, when another window signs in or out (forget what is shown; drop pending answers).
   recheck: once things are quiet, ask the server again. Returns the unsubscribe. */
export function onAuthChange(invalidate: () => void, recheck: () => void): () => void {
  const listener = { invalidate, recheck };
  listeners.add(listener);
  return () => { listeners.delete(listener); };
}
