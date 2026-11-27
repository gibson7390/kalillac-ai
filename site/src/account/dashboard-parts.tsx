/* The account dashboard's presentation (Phase 4C.3): formatting, the file list's arrangement and the meters.

   Nothing here asks the server for anything or knows which account is shown: every figure arrives from the account
   pages (account-pages.tsx), which read it for the current account only. These helpers format what they are given and
   never derive one server figure from another. */
import { type KeyboardEvent, type ReactNode, useRef } from 'react';
import type { StoredFile } from './account-api';

/* --- sizes, dates and times ------------------------------------------------------------------------------------- */

export function fileSize(bytes: number): string {
  if (bytes < 1024) return `${bytes} ${bytes === 1 ? 'byte' : 'bytes'}`;
  const kib = bytes / 1024;
  if (kib < 1024) return `${kib < 10 ? kib.toFixed(1) : Math.round(kib)} KB`;
  const mib = kib / 1024;
  if (mib < 1024) return `${mib < 10 ? mib.toFixed(1) : Math.round(mib)} MB`;
  const gib = mib / 1024;
  return `${gib < 10 ? gib.toFixed(1) : Math.round(gib)} GB`;
}

export function count(value: number, one: string, many: string): string {
  return `${value.toLocaleString('en-US')} ${value === 1 ? one : many}`;
}

function valid(iso: string | null | undefined): Date | null {
  if (!iso) return null;
  const date = new Date(iso);
  return Number.isNaN(date.getTime()) ? null : date;
}

/* A date in the customer's own time zone: "November 30, 2026" (long) or "Nov 30, 2026" (short). */
export function day(iso: string | null | undefined, style: 'long' | 'short' = 'long'): string | null {
  const date = valid(iso);
  return date ? new Intl.DateTimeFormat('en-US', { year: 'numeric', month: style, day: 'numeric' }).format(date) : null;
}

function localDayNumber(date: Date): number {
  return Math.floor(Date.UTC(date.getFullYear(), date.getMonth(), date.getDate()) / 86_400_000);
}

/* When a daily allowance begins again, in the customer's time zone and named: "today at 7:00 PM EST",
   "tomorrow at 12:00 AM GMT+1", or "on Dec 3 at 7:00 PM EST". */
export function resetPhrase(iso: string, now: Date = new Date()): string | null {
  const date = valid(iso);
  if (!date) return null;
  const time = new Intl.DateTimeFormat('en-US', { hour: 'numeric', minute: '2-digit', timeZoneName: 'short' }).format(date);
  const days = localDayNumber(date) - localDayNumber(now);
  if (days === 0) return `today at ${time}`;
  if (days === 1) return `tomorrow at ${time}`;
  const on = new Intl.DateTimeFormat('en-US', { month: 'short', day: 'numeric' }).format(date);
  return `on ${on} at ${time}`;
}

/* Whole days from now until `iso` (rounded up), or null for a missing or past moment. */
export function daysUntil(iso: string | null | undefined, now: Date = new Date()): number | null {
  const date = valid(iso);
  if (!date) return null;
  const ms = date.getTime() - now.getTime();
  return ms > 0 ? Math.ceil(ms / 86_400_000) : null;
}

/* --- what a stored file is --------------------------------------------------------------------------------------- */

export type FileGroup = 'doc' | 'sheet' | 'slides' | 'pdf' | 'image' | 'text' | 'other';

export const FILE_GROUP_LABELS: Record<FileGroup, string> = {
  doc: 'Documents', sheet: 'Spreadsheets and data', slides: 'Presentations', pdf: 'PDFs', image: 'Images',
  text: 'Text files', other: 'Other files',
};

const FILE_KINDS: Record<string, { label: string; tone: FileGroup }> = {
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

/* What a stored file is, from its name: a short badge, a plain description and its group. Presentation only. */
export function fileKind(filename: string): { badge: string; label: string; tone: FileGroup } {
  const dot = filename.lastIndexOf('.');
  const extension = dot > 0 ? filename.slice(dot + 1).toLowerCase() : '';
  const known = FILE_KINDS[extension];
  const badge = /^[a-z0-9]{1,4}$/.test(extension) ? extension.toUpperCase() : 'FILE';
  return { badge, label: known ? known.label : 'File', tone: known ? known.tone : 'other' };
}

/* --- the file list's arrangement: search, filters and order ----------------------------------------------------- */

export type FileSort = 'newest' | 'oldest' | 'name' | 'name-desc' | 'largest' | 'smallest' | 'expiring';
export type FileState = 'all' | 'available' | 'expired';
export type FileOrigin = 'all' | 'uploaded' | 'generated';

export const SORT_LABELS: Record<FileSort, string> = {
  newest: 'Newest first', oldest: 'Oldest first', name: 'Name, A to Z', 'name-desc': 'Name, Z to A',
  largest: 'Largest first', smallest: 'Smallest first', expiring: 'Available for the shortest time',
};

export type Arrangement = { query: string; sort: FileSort; group: FileGroup | 'all'; state: FileState; origin: FileOrigin };

export const DEFAULT_ARRANGEMENT: Arrangement = { query: '', sort: 'newest', group: 'all', state: 'all', origin: 'all' };

/* Case- and accent-insensitive, so "resume" finds "Résumé.docx". */
export function searchable(value: string): string {
  return value.normalize('NFKD').replace(/\p{M}/gu, '').toLocaleLowerCase('en-US');
}

const byName = new Intl.Collator('en-US', { numeric: true, sensitivity: 'base' });

function time(iso: string | null): number | null {
  const date = valid(iso);
  return date ? date.getTime() : null;
}

/* Missing dates sort after every known one, in either direction; ties fall back to the name. */
function byTime(a: number | null, b: number | null, direction: 1 | -1): number {
  if (a === null && b === null) return 0;
  if (a === null) return 1;
  if (b === null) return -1;
  return (a - b) * direction;
}

export function arrangeFiles(files: StoredFile[], arrangement: Arrangement): StoredFile[] {
  const query = searchable(arrangement.query.trim());
  const shown = files.filter((file) =>
    (!query || searchable(file.filename).includes(query))
    && (arrangement.group === 'all' || fileKind(file.filename).tone === arrangement.group)
    && (arrangement.state === 'all' || (arrangement.state === 'available') === file.available)
    && (arrangement.origin === 'all' || file.origin === arrangement.origin));
  const name = (a: StoredFile, b: StoredFile) => byName.compare(a.filename, b.filename);
  const order: Record<FileSort, (a: StoredFile, b: StoredFile) => number> = {
    newest: (a, b) => byTime(time(a.created_at), time(b.created_at), -1) || name(a, b),
    oldest: (a, b) => byTime(time(a.created_at), time(b.created_at), 1) || name(a, b),
    name, 'name-desc': (a, b) => name(b, a),
    largest: (a, b) => b.size - a.size || name(a, b),
    smallest: (a, b) => a.size - b.size || name(a, b),
    // Files still available first, the soonest to stop being available at the top; then those already expired.
    expiring: (a, b) => Number(b.available) - Number(a.available)
      || byTime(time(a.expires_at), time(b.expires_at), 1) || name(a, b),
  };
  return [...shown].sort(order[arrangement.sort]);
}

/* The groups present in the list, with how many files each holds, in a fixed order. */
export function groupsPresent(files: StoredFile[]): [FileGroup, number][] {
  const counts = new Map<FileGroup, number>();
  for (const file of files) {
    const tone = fileKind(file.filename).tone;
    counts.set(tone, (counts.get(tone) ?? 0) + 1);
  }
  return (Object.keys(FILE_GROUP_LABELS) as FileGroup[]).filter((group) => counts.has(group))
    .map((group) => [group, counts.get(group) ?? 0]);
}

/* --- meters ---------------------------------------------------------------------------------------------------------
   A horizontal bar with up to two filled parts (what is used, and what requests in progress are holding) over the
   track of what remains. The bar is a picture of the written figures beside it, never the only statement of them:
   role="meter" with a full text value for assistive technology, and the same figures as visible text. */

export type MeterTone = 'normal' | 'low' | 'out';

export function Meter({ label, valueText, max, used, reserved = 0, tone = 'normal', testid }: {
  label: string; valueText: string; max: number; used: number; reserved?: number; tone?: MeterTone; testid?: string;
}) {
  const part = (value: number) => `${Math.max(0, Math.min(100, (value / max) * 100))}%`;
  const usedClamped = Math.min(used, max);
  const reservedClamped = Math.max(0, Math.min(reserved, max - usedClamped));
  return (
    <div className="dash-meter" data-tone={tone} role="meter" aria-label={label} aria-valuemin={0} aria-valuemax={max}
         aria-valuenow={usedClamped} aria-valuetext={valueText} data-testid={testid}>
      <span className="dash-meter-used" style={{ width: part(usedClamped) }} />
      {reservedClamped > 0 && <span className="dash-meter-reserved" style={{ width: part(reservedClamped) }} />}
    </div>
  );
}

/* A state in words with a small marker before it (Phase 4C.3 refinement: no capsule). The marker's shape differs by
   tone, so the state never rests on colour alone: good a filled dot, info a ring, warn a filled diamond, muted a dash.
   The text is the statement; the marker only supports it. */
export type StatusTone = 'good' | 'info' | 'warn' | 'muted';
export function Status({ tone, children, testid }: { tone: StatusTone; children: ReactNode; testid?: string }) {
  return <span className={`dash-status dash-status-${tone}`} data-testid={testid}>{children}</span>;
}

/* The account's monogram: the first letter of the display name, or of the email when there is none. Decorative. */
export function initialOf(name: string | null, email: string): string {
  const source = (name ?? email).trim();
  const first = [...source][0] ?? '';
  return /\p{L}|\p{N}/u.test(first) ? first.toLocaleUpperCase('en-US') : '';
}

/* --- choice cards (Phase 4C.3 preferences) ----------------------------------------------------------------------------
   One radio group of cards, as the appearance control: only the chosen card is in the tab order, arrow keys move the
   choice (and focus) among the cards that can be chosen, and a card that cannot be chosen says why in its tag and to
   assistive technology. What a choice does is the caller's (onChoose). */

export type Choice<T> = { value: T; label: string; hint: string; tag?: string; disabled?: boolean; icon?: ReactNode };

export function ChoiceCards<T>({ choices, chosen, onChoose, labelledBy, describedBy, testid }: {
  choices: Choice<T>[]; chosen: T; onChoose: (value: T) => void; labelledBy: string; describedBy?: string; testid: string;
}) {
  const group = useRef<HTMLDivElement>(null);
  const available = choices.filter((choice) => !choice.disabled);
  const onKey = (event: KeyboardEvent<HTMLButtonElement>, value: T) => {
    const step = event.key === 'ArrowRight' || event.key === 'ArrowDown' ? 1
      : event.key === 'ArrowLeft' || event.key === 'ArrowUp' ? -1 : 0;
    if (!step || !available.length) return;
    event.preventDefault();
    const index = available.findIndex((choice) => choice.value === value);
    const next = available[(index + step + available.length) % available.length];
    onChoose(next.value);
    const position = choices.indexOf(next);
    group.current?.querySelectorAll<HTMLButtonElement>('[role="radio"]')[position]?.focus();
  };
  const focusable = choices.some((choice) => choice.value === chosen && !choice.disabled) ? chosen : available[0]?.value;
  return (
    <div ref={group} className="dash-choices" role="radiogroup" aria-labelledby={labelledBy} aria-describedby={describedBy}
         data-count={choices.length} data-testid={testid}>
      {choices.map((choice, index) => (
        <button key={String(choice.value)} type="button" role="radio" className="dash-choice"
                aria-checked={choice.value === chosen} aria-disabled={choice.disabled || undefined}
                tabIndex={choice.value === focusable ? 0 : -1} data-testid={`${testid}-${String(choice.value)}`}
                onClick={() => { if (!choice.disabled) onChoose(choice.value); }}
                onKeyDown={(event) => onKey(event, choice.value)} aria-describedby={`${testid}-hint-${index}`}>
          <span className="dash-choice-top">
            {choice.icon && <span className="dash-choice-icon" aria-hidden="true">{choice.icon}</span>}
            <span className="dash-choice-label">{choice.label}</span>
            {choice.tag && <span className="dash-choice-tag">{choice.tag}</span>}
          </span>
          <span className="dash-choice-hint" id={`${testid}-hint-${index}`}>{choice.hint}</span>
        </button>
      ))}
    </div>
  );
}
