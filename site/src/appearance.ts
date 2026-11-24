/* Kalillac appearance for the site: Light, Dark or System (Phase 4C.1).

   What is shown is data-theme on <html> ("light" or "dark"); the stylesheets do the rest. public/appearance-init.js
   sets it before the first frame; this module keeps it current afterwards (a choice made here, a change of the
   device's own setting while on System, a choice made in another tab) and lets a control read and change it.

   The choice is the only thing stored, and this module and that script are the site's only use of localStorage:
   one key, "kalillac.appearance", whose value is exactly "light" or "dark". System is the absence of the key, so a
   browser that never chose has nothing stored. It holds nothing about the visitor, an account or a conversation and
   is never sent anywhere. The chat (frontend/appearance.js) uses the same key. */
import { useSyncExternalStore } from 'react';

export type Appearance = 'light' | 'dark' | 'system';

const KEY = 'kalillac.appearance';
const media = typeof window.matchMedia === 'function' ? window.matchMedia('(prefers-color-scheme: dark)') : null;
const listeners = new Set<() => void>();
// A choice this browser would not let the page store still holds for this page.
let unsaved: Appearance | null = null;
let current: Appearance = 'system';

function saved(): Appearance {
  if (unsaved) return unsaved;
  try {
    const value = window.localStorage.getItem(KEY);
    return value === 'light' || value === 'dark' ? value : 'system';
  } catch {
    return 'system';
  }
}

function apply() {
  current = saved();
  const dark = current === 'dark' || (current === 'system' && !!media?.matches);
  document.documentElement.setAttribute('data-theme', dark ? 'dark' : 'light');
  document.documentElement.setAttribute('data-appearance', current);
  listeners.forEach((listener) => listener());
}

export function chooseAppearance(choice: Appearance) {
  // Only these two words are ever stored; anything else (TypeScript's types are not there at run time) is System.
  if (choice !== 'light' && choice !== 'dark') choice = 'system';
  unsaved = null;
  try {
    if (choice === 'system') window.localStorage.removeItem(KEY);
    else window.localStorage.setItem(KEY, choice);
    if (saved() !== choice) unsaved = choice;
  } catch {
    unsaved = choice;
  }
  apply();
}

function subscribe(listener: () => void) {
  listeners.add(listener);
  return () => { listeners.delete(listener); };
}

export function useAppearance(): Appearance {
  return useSyncExternalStore(subscribe, () => current);
}

apply();
media?.addEventListener?.('change', apply);
window.addEventListener('storage', (event) => {
  if (event.key === KEY || event.key === null) { unsaved = null; apply(); }
});
