/* The FAQ at /faq: categories, search across questions and answers, and expandable answers.

   App.tsx supplies the page shell (skip link, header, footer) and what the deployment offers; this module renders
   the main content from faq-content.ts. It loads only on /faq (React.lazy), so no other page carries it.

   - Each answer is a disclosure: a button inside the question's heading, aria-expanded and aria-controls naming the
     answer, which is `hidden` while closed. Buttons are native, so Enter and Space work everywhere.
   - Search matches every word typed, in any order, against the question, its answer and its keywords, ignoring case,
     accents and the kind of apostrophe. Matches show a short excerpt from the answer; the result count is
     announced once typing pauses. Escape in the field clears it.
   - Stable links: /faq#<category id> scrolls to a category and /faq#<question id> opens that answer, scrolls to it
     and focuses its question; a search that would hide the target is cleared first. Opening an answer never
     changes the address, and nothing is stored anywhere. */
import { type ReactNode, useCallback, useEffect, useMemo, useRef, useState } from 'react';
import { Link } from 'wouter';
import { ChevronDown, Search, X } from 'lucide-react';
import { FAQ, FAQ_REVIEWED, type Answer, type Offer, answerText, resolveEntry } from './faq-content';
import './faq.css';

type Item = { id: string; question: string; answer: Answer; text: string; haystack: string };
type Group = { id: string; title: string; unavailable?: string; items: Item[] };

const ANNOUNCE_MS = 450;
const EXCERPT = 150;
const MAX_QUERY = 120;

/* Case, accents and apostrophes never decide a match: "cant" finds "can’t", "resume" finds "résumé". */
function fold(text: string): string {
  return text.normalize('NFD').replace(/[̀-ͯ]/g, '').replace(/['’‘`]/g, '').replace(/[“”]/g, '"')
    .toLowerCase();
}

function termsOf(query: string): string[] {
  return fold(query).split(/[\s,.;:!?()]+/).filter(Boolean).slice(0, 8);
}

const escapeRegExp = (text: string) => text.replace(/[.*+?^${}()|[\]\\]/g, '\\$&');

/* One pattern that finds any term in the original text, an apostrophe allowed between any two of its letters. */
function highlighter(terms: string[]): RegExp | null {
  if (!terms.length) return null;
  const parts = [...terms].sort((a, b) => b.length - a.length)
    .map((term) => Array.from(term, (char) => escapeRegExp(char)).join("['’]?"));
  return new RegExp(`(${parts.join('|')})`, 'gi');
}

function marked(text: string, pattern: RegExp | null): ReactNode {
  if (!pattern) return text;
  return text.split(pattern).map((part, index) => (index % 2 === 1 ? <mark key={index}>{part}</mark> : part));
}

function Target({ href, children }: { href: string; children: ReactNode }) {
  if (href.startsWith('#') || href.startsWith('mailto:') || href.startsWith('/app/')) return <a href={href}>{children}</a>;
  if (/^https:\/\//.test(href)) return <a href={href} target="_blank" rel="noopener noreferrer">{children}</a>;
  return <Link href={href}>{children}</Link>;
}

function inline(text: string, pattern: RegExp | null): ReactNode[] {
  return text.split(/(\[[^\]]+\]\([^)]+\))/).map((part, index) => {
    const link = /^\[([^\]]+)\]\(([^)]+)\)$/.exec(part);
    return link
      ? <Target key={index} href={link[2]}>{marked(link[1], pattern)}</Target>
      : <span key={index}>{marked(part, pattern)}</span>;
  });
}

function AnswerBody({ answer, pattern }: { answer: Answer; pattern: RegExp | null }) {
  return <>{answer.map((block, index) => (typeof block === 'string'
    ? <p key={index}>{inline(block, pattern)}</p>
    : <ul key={index}>{block.map((line, item) => <li key={item}>{inline(line, pattern)}</li>)}</ul>))}</>;
}

/* A short window of the answer around its first match, for a search result whose answer is closed. */
function excerpt(text: string, terms: string[]): string | null {
  const folded = fold(text);
  let at = -1;
  for (const term of terms) {
    const found = folded.indexOf(term);
    if (found !== -1 && (at === -1 || found < at)) at = found;
  }
  if (at === -1) return null;
  // Whole words only: the window starts after a space and ends before one.
  let start = Math.max(0, at - 40);
  if (start > 0) start = text.indexOf(' ', start) + 1 || start;
  let end = Math.min(text.length, start + EXCERPT);
  if (end < text.length) end = text.lastIndexOf(' ', end) > at ? text.lastIndexOf(' ', end) : end;
  return `${start > 0 ? '…' : ''}${text.slice(start, end).trim()}${end < text.length ? '…' : ''}`;
}

/* The id a fragment names, or null. The fragment is the visitor's own address, so it can be anything: a malformed
   percent-escape makes decodeURIComponent throw, and is treated as naming nothing. */
function fragmentId(hash: string): string | null {
  const raw = hash.replace(/^#/, '');
  if (!raw) return null;
  try {
    return decodeURIComponent(raw);
  } catch {
    return null;
  }
}

function useCurrentCategory(ids: string[]) {
  const [current, setCurrent] = useState<string | null>(null);
  const key = ids.join(' ');
  useEffect(() => {
    if (typeof IntersectionObserver !== 'function') return;
    const visible = new Set<string>();
    const observer = new IntersectionObserver((entries) => {
      for (const entry of entries) {
        if (entry.isIntersecting) visible.add(entry.target.id);
        else visible.delete(entry.target.id);
      }
      const first = ids.find((id) => visible.has(id));
      if (first) setCurrent(first);
    }, { rootMargin: '-96px 0px -55% 0px' });
    for (const id of ids) {
      const element = document.getElementById(id);
      if (element) observer.observe(element);
    }
    return () => observer.disconnect();
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [key]);
  return current;
}

export default function FaqPage({ offer, focusHeading }: { offer: Offer; focusHeading: boolean }) {
  const groups: Group[] = useMemo(() => FAQ.map((category) => ({
    id: category.id, title: category.title, unavailable: category.unavailable,
    items: category.entries.flatMap((entry) => {
      const answer = resolveEntry(entry, offer);
      if (!answer) return [];
      const text = answerText(answer);
      return [{ id: entry.id, question: entry.question, answer, text,
        haystack: fold(`${entry.question} ${text} ${entry.keywords ?? ''} ${category.title}`) }];
    }),
  })), [offer]);

  const [query, setQuery] = useState('');
  const [open, setOpen] = useState<Set<string>>(() => new Set());
  const [announced, setAnnounced] = useState('');
  const heading = useRef<HTMLHeadingElement>(null);
  const field = useRef<HTMLInputElement>(null);

  const terms = useMemo(() => termsOf(query), [query]);
  const searching = terms.length > 0;
  const pattern = useMemo(() => highlighter(terms), [terms]);
  const shown = useMemo(() => (searching
    ? groups.map((group) => ({ ...group, items: group.items.filter((item) => terms.every((term) => item.haystack.includes(term))) }))
        .filter((group) => group.items.length > 0)
    : groups), [groups, searching, terms]);
  const matches = shown.reduce((sum, group) => sum + group.items.length, 0);
  const current = useCurrentCategory(shown.map((group) => group.id));

  useEffect(() => {
    if (!searching) { setAnnounced(''); return; }
    const said = matches === 0 ? `No answers match “${query.trim()}”.`
      : `${matches} ${matches === 1 ? 'answer matches' : 'answers match'} “${query.trim()}”.`;
    const timer = window.setTimeout(() => setAnnounced(said), ANNOUNCE_MS);
    return () => window.clearTimeout(timer);
  }, [searching, matches, query]);

  /* Opens a linked question or scrolls to a linked category, clearing a search that would hide it. A fragment that
     names nothing here (unknown, not offered on this deployment, or not decodable at all, such as "#%") is ignored:
     the page, its search, what is open and the focus stay exactly as they were. */
  const reveal = useCallback((hash: string) => {
    const id = fragmentId(hash);
    if (!id) return false;
    const group = groups.find((candidate) => candidate.id === id);
    const owner = groups.find((candidate) => candidate.items.some((item) => item.id === id));
    if (!group && !owner) return false;
    setQuery('');
    if (owner) setOpen((now) => new Set(now).add(id));
    requestAnimationFrame(() => requestAnimationFrame(() => {
      const target = document.getElementById(id);
      if (!target) return;
      // An immediate jump, as the site's own navigation makes (App.tsx jumpTo): the inline value briefly overrides
      // the smooth scrolling the stylesheet sets, and is read back so the browser applies it first.
      const root = document.documentElement;
      const previous = root.style.scrollBehavior;
      root.style.scrollBehavior = 'auto';
      void getComputedStyle(root).scrollBehavior;
      target.scrollIntoView({ block: 'start' });
      root.style.scrollBehavior = previous;
      const focusable = owner ? document.getElementById(`${id}-question`) : document.getElementById(`${id}-title`);
      focusable?.focus({ preventScroll: true });
    }));
    return true;
  }, [groups]);

  useEffect(() => {
    const opened = reveal(window.location.hash);
    if (!opened && focusHeading) heading.current?.focus({ preventScroll: true });
    const onHash = () => { reveal(window.location.hash); };
    // A link to the fragment already in the address fires no hashchange: reveal it again on the click itself.
    const onClick = (event: MouseEvent) => {
      const link = (event.target as Element | null)?.closest?.('a[href^="#"]');
      if (link && link.getAttribute('href') === window.location.hash) reveal(window.location.hash);
    };
    window.addEventListener('hashchange', onHash);
    document.addEventListener('click', onClick);
    return () => { window.removeEventListener('hashchange', onHash); document.removeEventListener('click', onClick); };
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, []);

  const toggle = (id: string) => setOpen((now) => {
    const next = new Set(now);
    if (next.has(id)) next.delete(id); else next.add(id);
    return next;
  });
  const clear = () => { setQuery(''); field.current?.focus(); };

  return (
    <main className="doc faq" id="main" data-testid="faq-page">
      <div className="doc-shell faq-shell">
        <div className="doc-head">
          <Link href="/" className="doc-home" data-testid="link-doc-home">← Home</Link>
          <h1 className="doc-title" ref={heading} tabIndex={-1}>Frequently asked questions</h1>
          <p className="doc-lede">Short answers about using Kalillac. The <Link href="/privacy">Privacy</Link> page and the <Link href="/terms">Terms</Link> have the full detail.</p>
          <form className="faq-search" role="search" aria-label="FAQ" onSubmit={(event) => event.preventDefault()}>
            <label className="faq-search-label" htmlFor="faq-search-input">Search questions and answers</label>
            <div className="faq-search-field">
              <Search size={18} strokeWidth={2} className="faq-search-icon" aria-hidden="true" />
              <input ref={field} id="faq-search-input" type="search" value={query} maxLength={MAX_QUERY} autoComplete="off"
                     spellCheck={false} enterKeyHint="search" aria-describedby="faq-search-status"
                     onChange={(event) => setQuery(event.target.value)}
                     onKeyDown={(event) => { if (event.key === 'Escape' && query) { event.preventDefault(); setQuery(''); } }}
                     data-testid="faq-search" />
              {query && (
                <button type="button" className="faq-search-clear" onClick={clear} aria-label="Clear search" data-testid="faq-clear">
                  <X size={18} strokeWidth={2} aria-hidden="true" />
                </button>
              )}
            </div>
            <p id="faq-search-status" className="faq-search-status" role="status" aria-live="polite" data-testid="faq-status">{announced}</p>
          </form>
        </div>

        <nav className="doc-toc faq-toc" aria-label="FAQ categories" data-testid="faq-categories" hidden={shown.length === 0}>
          <h2>{searching ? 'Matching categories' : 'Categories'}</h2>
          <ol>
            {shown.map((group) => (
              <li key={group.id}>
                <a href={`#${group.id}`} aria-current={current === group.id ? 'location' : undefined} data-testid={`faq-nav-${group.id}`}>
                  <span>{group.title}</span>
                  {searching && <span className="faq-toc-count" aria-label={`${group.items.length} ${group.items.length === 1 ? 'match' : 'matches'}`}>{group.items.length}</span>}
                </a>
              </li>
            ))}
          </ol>
        </nav>

        <div className="doc-body faq-body">
          {searching && matches === 0 && (
            <div className="faq-empty" data-testid="faq-empty">
              <h2>No answers match “{query.trim()}”</h2>
              <p>Try fewer or different words, or clear the search to browse every category.</p>
              <div className="faq-empty-actions">
                <button type="button" className="faq-button" onClick={clear} data-testid="faq-empty-clear">Clear search</button>
                <a className="faq-link" href="#how-to-contact" data-testid="faq-empty-contact">Contact support</a>
              </div>
            </div>
          )}
          {shown.map((group) => (
            <section key={group.id} id={group.id} className="doc-section faq-category" aria-labelledby={`${group.id}-title`}
                     data-testid={`faq-category-${group.id}`}>
              <h2 id={`${group.id}-title`} tabIndex={-1}>{group.title}</h2>
              {group.items.length === 0 && group.unavailable && <p className="faq-unavailable">{group.unavailable}</p>}
              {group.items.map((item) => {
                const isOpen = open.has(item.id);
                const glimpse = searching && !isOpen ? excerpt(item.text, terms) : null;
                return (
                  <div key={item.id} id={item.id} className="faq-item" data-open={isOpen || undefined} data-testid={`faq-item-${item.id}`}>
                    <h3 className="faq-question">
                      <button type="button" id={`${item.id}-question`} aria-expanded={isOpen} aria-controls={`${item.id}-answer`}
                              onClick={() => toggle(item.id)}>
                        <span>{marked(item.question, pattern)}</span>
                        <ChevronDown size={18} strokeWidth={2} className="faq-chevron" aria-hidden="true" />
                      </button>
                    </h3>
                    {glimpse && <p className="faq-excerpt" aria-hidden="true">{marked(glimpse, pattern)}</p>}
                    <div id={`${item.id}-answer`} className="faq-answer" hidden={!isOpen}>
                      <AnswerBody answer={item.answer} pattern={pattern} />
                      <a className="faq-permalink" href={`#${item.id}`} data-testid={`faq-link-${item.id}`}>Link to this answer</a>
                    </div>
                  </div>
                );
              })}
            </section>
          ))}
          <p className="doc-updated">{FAQ_REVIEWED}</p>
        </div>
      </div>
    </main>
  );
}
