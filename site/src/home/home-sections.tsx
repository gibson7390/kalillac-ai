import { type ReactNode, type RefObject, useEffect, useLayoutEffect, useRef, useState } from 'react';
import { ArrowRight, Check, CloudUpload, CornerDownLeft, Crown, FileText, Folder, FolderOpen, Globe, Infinity as InfinityIcon,
  Layers, MessageSquare, MessageSquareMore, MessageSquareText, ShieldCheck, Sparkles, UserPlus, UserRound,
  Webhook } from 'lucide-react';
import { Link } from 'wouter';
import { SampleGallery } from './document-showcase';

/* The homepage below the composer (App.tsx assembles it). What a deployment offers decides what is said: `accounts`
   and `files` are the page's own marks (data-kalillac-accounts / data-kalillac-files, read once in App.tsx), so a
   deployment without them names neither. Plan facts beyond these (prices, limits) live on the Premium page, which
   reads them from the server: nothing here states an amount or a limit it cannot check.
   Deep reasoning is named for Premium wherever accounts are offered: the plan facts (/api/plan) reserve it for
   Premium (reasoning.premium_only = ["deep"]); the Premium page reads that answer live. */
export type Offer = { accounts: boolean; files: boolean; premiumHref: string; createHref: string; chatHref: string;
  billingHref: string; spacesHref: string };
/* Who the page is speaking to (App.tsx, from customer-session.ts). 'pending': the server has not answered yet, so
   nothing account-related is claimed. A customer's plan is 'checking' until the entitlement answers. This decides
   only what is offered; the server decides what an account may do. */
export type Viewer = { kind: 'pending' | 'visitor' } | { kind: 'customer'; plan: 'checking' | 'free' | 'paid' | 'unresolved' };

function Ticks({ items }: { items: ReactNode[] }) {
  return <ul className="m-ticks">{items.map((item, index) => <li key={index}><Check size={16} strokeWidth={2.6} aria-hidden="true" /><span>{item}</span></li>)}</ul>;
}

const DEEP = <>Access advanced reasoning <span className="m-gold">(Deep)</span></>;

/* What each way of using Kalillac includes, side by side (owner-approved reference, 2026-12-03). Only what the code
   enforces: temporary chat for everyone, Spaces for any signed-in account (no paid gate), files for Premium (the file
   service's paid tier), Deep for Premium (the plan facts). Each card's action follows who is reading. */
function PlanComparison({ offer, viewer }: { offer: Offer; viewer: Viewer }) {
  const customer = viewer.kind === 'customer';
  const plan = customer ? viewer.plan : null;
  const yours = plan === 'free' ? 'free' : plan === 'paid' ? 'premium' : null;
  const pending = viewer.kind === 'pending' || plan === 'checking';
  type Card = { key: 'none' | 'free' | 'premium'; icon: ReactNode; name: string; line: string; items: ReactNode[];
    action: ReactNode; linePending?: boolean };
  /* The free card speaks to who is reading (the same session answer as "Your plan"); until the server has answered it
     says nothing. */
  const freeLine = plan === 'free' ? 'You’re on the Free plan.' : plan === 'paid' ? 'Included with your Premium plan.'
    : customer ? 'Included with your account.' : 'Create a free account.';
  const cards: Card[] = [
    { key: 'none', icon: <MessageSquare size={26} strokeWidth={1.9} />, name: 'Start immediately', line: 'No account required.',
      items: ['Temporary chat session', 'Research, writing, code and learning', 'Current web search with sources'],
      action: <a href={offer.chatHref} className="m-plan-action m-plan-action-outline" data-testid="link-plans-chat">
        <MessageSquare size={19} aria-hidden="true" />Start chatting</a> },
    { key: 'free', icon: <UserPlus size={26} strokeWidth={1.9} />, name: 'Make it yours', line: freeLine, linePending: pending,
      items: ['Everything in a temporary chat', 'Spaces to save conversations by project', 'Access your Spaces from any device'],
      action: customer
        ? <a href={offer.spacesHref} className="m-plan-action m-plan-action-blue" data-testid="link-plans-spaces">
            <Layers size={19} aria-hidden="true" />Open My Spaces</a>
        : <Link href={offer.createHref} className="m-plan-action m-plan-action-blue" data-account-pending={pending || undefined}
            data-testid="link-plans-create"><UserPlus size={19} aria-hidden="true" />Create free account</Link> },
    { key: 'premium', icon: <Crown size={28} strokeWidth={1.9} />, name: 'Kalillac Premium', line: 'Unlock more capabilities.',
      items: ['Everything in a free account',
        ...(offer.files ? ['Create Word, Excel, PowerPoint and PDF files', 'Upload files for summaries, analysis and revisions'] : []),
        DEEP],
      action: plan === 'paid'
        ? <Link href={offer.billingHref} className="m-plan-action m-plan-action-gold" data-testid="link-plans-manage">
            <Sparkles size={19} aria-hidden="true" />Manage subscription</Link>
        : <Link href={offer.premiumHref} className="m-plan-action m-plan-action-gold" data-account-pending={pending || undefined}
            data-testid="link-plans-premium"><Sparkles size={19} aria-hidden="true" />{plan === 'free' ? 'Upgrade to Premium' : 'Explore Premium'}</Link> },
  ];
  return (
    <div className="m-plans" data-testid="plan-comparison">
      <h3 className="m-plans-title">Three ways to use Kalillac</h3>
      <ol className="m-plans-list">
        {cards.map(card => (
          <li key={card.key} className={`m-plan m-plan-${card.key}`} data-testid={`plan-${card.key}`}
            aria-current={yours === card.key || undefined}>
            <div className="m-plan-head">
              <span className="m-plan-icon" aria-hidden="true">{card.icon}</span>
              <div className="m-plan-heading">
                <p className="m-plan-name">{card.name}{yours === card.key && <span className="m-plan-yours" data-testid="plan-yours">Your plan</span>}</p>
                <p className="m-plan-line" data-account-pending={card.linePending || undefined}>{card.line}</p>
              </div>
            </div>
            <Ticks items={card.items} />
            <div className="m-plan-foot">{card.action}</div>
          </li>))}
      </ol>
    </div>
  );
}

export function PremiumSection({ offer, viewer }: { offer: Offer; viewer: Viewer }) {
  const features: { key: string; icon: ReactNode; text: ReactNode }[] = offer.files ? [
    { key: 'create', icon: <Layers size={26} strokeWidth={1.8} />, text: 'Create Word, Excel, PowerPoint and PDF files' },
    { key: 'upload', icon: <CloudUpload size={26} strokeWidth={1.8} />, text: 'Upload your own files for summaries, analysis and revisions' },
    { key: 'deep', icon: <Sparkles size={26} strokeWidth={1.8} />, text: <>{DEEP} for more detailed answers</> },
    { key: 'free', icon: <InfinityIcon size={26} strokeWidth={1.8} />, text: 'Everything in a free account, including Spaces' },
    { key: 'download', icon: <FolderOpen size={26} strokeWidth={1.8} />, text: 'Download your files from chat or My Files, available for 30 days' },
  ] : [
    { key: 'free', icon: <InfinityIcon size={26} strokeWidth={1.8} />, text: 'Everything in a free account, including Spaces' },
    { key: 'deep', icon: <Sparkles size={26} strokeWidth={1.8} />, text: <>{DEEP} for more detailed answers</> },
  ];
  const plan = viewer.kind === 'customer' ? viewer.plan : null;
  // Nothing about the visitor's plan is said until the server has said it.
  const pending = viewer.kind === 'pending' || plan === 'checking';
  const member = plan === 'paid';
  const name = <span className="m-premium-name">Kalillac <span className="m-gold">Premium</span></span>;
  const heading = member ? <>You’re on {name}</> : plan === 'unresolved' ? name : <>Upgrade to {name}</>;
  const lead = member
    ? (offer.files ? 'Your plan includes real files: documents Kalillac creates for you, and files you bring to it.'
      : 'Your account is on Kalillac Premium. The Premium page lists exactly what it includes.')
    : offer.files ? 'Unlock more power, create real documents, work with your own files and get deeper, more detailed answers.'
    : 'Premium adds more to a Kalillac account. The Premium page lists exactly what it includes.';
  const action = member
    ? <Link href={offer.billingHref} className="m-button m-button-gold" data-testid="link-home-manage">Manage your subscription <ArrowRight size={18} aria-hidden="true" /></Link>
    : <Link href={offer.premiumHref} className="m-button m-button-gold" data-account-pending={pending || undefined} data-testid="link-home-premium">
        <Sparkles size={20} aria-hidden="true" />{plan === 'free' ? 'Upgrade to Premium' : 'See what Premium includes'} <ArrowRight size={18} aria-hidden="true" /></Link>;
  return (
    <section className="m-premium" id="premium" aria-labelledby="premium-heading" data-testid="section-premium">
      <div className="container-wide">
        <div className={`m-premium-panel${offer.files ? '' : ' m-premium-panel-plain'}`}>
          <svg className="m-premium-lines" viewBox="0 0 1200 600" preserveAspectRatio="none" aria-hidden="true" focusable="false">
            <path d="M-40 520 C 240 430, 420 560, 700 470 S 1080 300, 1260 330" />
            <path d="M-40 560 C 280 480, 460 600, 740 510 S 1100 350, 1260 380" />
            <path d="M560 -30 C 760 120, 980 60, 1260 -10" />
          </svg>
          <div className="m-premium-copy">
            <div className="m-premium-lead" data-account-pending={pending || undefined} data-testid="premium-lead">
              <span className="m-crown" aria-hidden="true"><Crown size={30} strokeWidth={1.9} /></span>
              <h2 id="premium-heading">{heading}</h2>
              <p>{lead}</p>
              {action}
            </div>
            <ul className="m-premium-features">
              {features.map(({ key, icon, text }) => (
                <li key={key} className={`m-feature m-feature-${key}`}><span className="m-feature-icon" aria-hidden="true">{icon}</span><span>{text}</span></li>))}
            </ul>
          </div>
          {offer.files && <SampleGallery heading={<h3 className="m-gallery-title">See what Kalillac can create</h3>} />}
        </div>
        <PlanComparison offer={offer} viewer={viewer} />
      </div>
    </section>
  );
}

/* How it works (owner-approved concept, Codex PASS WITH CONDITIONS, 2026-12-04): what happens after Send, as Kalillac
   actually does it -- the customer's prompt goes to Kalillac, which checks it and prepares the request, searches the web
   only when a question needs it (Brave first, Tavily as a fallback; the branch leaves Kalillac and returns to it), sends
   it to OpenAI, receives the AI's answer back and returns the complete answer (never streamed) to the customer. Nothing
   goes from OpenAI to the customer directly.
   One semantic list carries every word, in reading order; two connector layouts draw the route: on wide screens one SVG
   measured from the stages themselves (horizontal route, the research branch above Kalillac, the return path below),
   on narrower screens a vertical spine drawn per stage, with research as a side branch. Encryption is shown only on
   network links, and only as HTTPS in transit: the link from the visitor reads HTTPS only when this page itself was
   served over HTTPS (the local preview is plain HTTP). The motion is one finite sequence, played at most once per page
   view (useFlowMotion), never under reduced motion; without it every part is drawn as it is at rest. */
type Box = { l: number; t: number; r: number; b: number; cx: number; cy: number };
type Wires = { w: number; h: number; send: string; ask: string; answer: string; out: string; back: string; deliver: string };

const FLOW_WIDE = '(min-width: 1181px)';

function useFlowWires(stage: RefObject<HTMLDivElement | null>) {
  const [wires, setWires] = useState<Wires | null>(null);
  useLayoutEffect(() => {
    const root = stage.current;
    if (!root || typeof window.matchMedia !== 'function') return;
    const wide = window.matchMedia(FLOW_WIDE);
    const box = (name: string): Box | null => {
      const el = root.querySelector<HTMLElement>(`[data-flow-card="${name}"]`);
      if (!el) return null;
      const o = root.getBoundingClientRect(), r = el.getBoundingClientRect();
      const l = r.left - o.left, t = r.top - o.top;
      return { l, t, r: l + r.width, b: t + r.height, cx: l + r.width / 2, cy: t + r.height / 2 };
    };
    const draw = () => {
      if (!wide.matches) { setWires(null); return; }
      const p = box('prompt'), k = box('kalillac'), s = box('research'), o = box('openai'), back = box('back'), r = box('response');
      if (!p || !k || !s || !o || !back || !r) { setWires(null); return; }
      const y = k.cy, lane = 22, gap = 9, round = 18;
      const low = Math.max(k.b + 30, back.t - 14);
      const f = (n: number) => n.toFixed(1);
      setWires({
        w: root.clientWidth, h: root.clientHeight,
        send: `M${f(p.r + gap)} ${f(y)}H${f(k.l - gap)}`,
        ask: `M${f(k.r + gap)} ${f(y - lane)}H${f(o.l - gap)}`,
        answer: `M${f(o.l - gap)} ${f(y + lane)}H${f(k.r + gap)}`,
        out: `M${f(k.cx - 20)} ${f(k.t - gap)}V${f(s.b + gap)}`,
        back: `M${f(k.cx + 20)} ${f(s.b + gap)}V${f(k.t - gap)}`,
        deliver: `M${f(k.cx)} ${f(k.b + gap)}V${f(low - round)}Q${f(k.cx)} ${f(low)} ${f(k.cx + round)} ${f(low)}` +
                 `H${f(r.cx - round)}Q${f(r.cx)} ${f(low)} ${f(r.cx)} ${f(low - round)}V${f(r.b + gap)}`,
      });
    };
    draw();
    const ro = new ResizeObserver(draw);
    ro.observe(root);
    const onWide = () => draw();
    wide.addEventListener?.('change', onWide);
    return () => { ro.disconnect(); wide.removeEventListener?.('change', onWide); };
  }, [stage]);
  return wires;
}

// The route's motion is one sequence per page view: 'idle' until the section is first seen, then 'playing' (only when
// the visitor has not asked for reduced motion at that moment; otherwise straight to 'done'), then 'done' for good.
// 'playing' ends when every animation of the sequence has finished or been cancelled, or as soon as the layout
// (FLOW_WIDE) or the motion preference changes, or after FLOW_SETTLE_MS at the latest. Only 'playing' carries the
// is-playing class the animations hang on, with is-wide fixed for the whole pass when it starts in the wide layout (the
// stylesheet chooses the pass by that class, never by a width query, so a resize mid-pass cannot switch or restart
// animations before the change is reported here). Nothing ever sets 'playing' again: scrolling back, resizing across the
// breakpoint, toggling reduced motion or redrawing the connectors cannot restart it. Every animation ends where the
// drawing rests without it, so removing the classes changes nothing on screen.
// The layout and the motion preference are read once, when the section is first seen; the listeners start only after
// that render commits, so a change in between would never be reported to them. They therefore check both again as
// they start (before the first frame of the pass is painted) and end the pass at once if either differs.
type FlowMotion = 'idle' | 'playing' | 'done';
const FLOW_STILL = '(prefers-reduced-motion: reduce)';
const FLOW_SETTLE_MS = 8000;

function useFlowMotion(target: RefObject<HTMLElement | null>) {
  const [motion, setMotion] = useState<FlowMotion>('idle');
  const [wide, setWide] = useState(false);
  useEffect(() => {
    const el = target.current;
    if (!el) return;
    if (typeof IntersectionObserver !== 'function' || typeof window.matchMedia !== 'function') { setMotion('done'); return; }
    const io = new IntersectionObserver((entries) => {
      if (!entries.some((e) => e.isIntersecting)) return;
      io.disconnect();
      const still = window.matchMedia(FLOW_STILL).matches;
      setWide(window.matchMedia(FLOW_WIDE).matches);
      setMotion((now) => (now !== 'idle' ? now : still ? 'done' : 'playing'));
    }, { threshold: 0.35 });
    io.observe(el);
    return () => io.disconnect();
  }, [target]);
  useLayoutEffect(() => {
    const el = target.current;
    if (motion !== 'playing' || !el) return;
    let over = false;
    // The classes go at once, not on React's next render, so nothing of the pass outlives the change that ended it.
    const finish = () => { if (!over) { over = true; el.classList.remove('is-playing', 'is-wide'); setMotion('done'); } };
    const [layout, still] = [window.matchMedia(FLOW_WIDE), window.matchMedia(FLOW_STILL)];
    const queries = [layout, still];
    queries.forEach((q) => q.addEventListener?.('change', finish));
    const timer = window.setTimeout(finish, FLOW_SETTLE_MS);
    if (layout.matches !== wide || still.matches) finish();
    // The class is on the element by now, so the sequence's animations exist (getAnimations brings styles up to date).
    const sequence = typeof el.getAnimations === 'function' ? el.getAnimations({ subtree: true }) : [];
    if (sequence.length === 0) finish();
    else void Promise.allSettled(sequence.map((a) => a.finished)).then(finish);
    return () => { over = true; window.clearTimeout(timer); queries.forEach((q) => q.removeEventListener?.('change', finish)); };
  }, [motion, wide, target]);
  return { motion, wide };
}

// The narrow layout's route: one segment from this stage to the next (with an arrowhead, unless the route continues).
function Spine({ head = true }: { head?: boolean }) {
  return (
    <svg className="m-flow-spine" aria-hidden="true" focusable="false">
      <line x1="22" y1="0" x2="22" y2="100%" markerEnd={head ? 'url(#m-flow-v-head)' : undefined} />
    </svg>
  );
}

function FlowLink({ secure, label }: { secure: boolean; label: string }) {
  return (
    <span className="m-flow-link" data-secure={secure ? 'true' : 'false'}>
      {label}
    </span>
  );
}

export function HowItWorks({ offer }: { offer: Offer }) {
  const stage = useRef<HTMLDivElement>(null);
  const panel = useRef<HTMLDivElement>(null);
  const wires = useFlowWires(stage);
  const { motion, wide } = useFlowMotion(panel);
  // The visitor's own connection is HTTPS only when this page was served over HTTPS (the public site), never on the
  // plain-HTTP local preview. Kalillac's links to OpenAI and the search providers are HTTPS.
  const [secureHere] = useState(() => typeof window !== 'undefined' && window.location.protocol === 'https:');
  const checks = ['Validates your request', 'Checks available capabilities', 'Applies the permitted reasoning setting',
    'Prepares the AI request'];
  return (
    <section className="m-how" id="how-it-works" aria-labelledby="how-heading" data-testid="section-how">
      <div className="container-wide">
        <div ref={panel} className={`m-flow${motion === 'playing' ? ` is-playing${wide ? ' is-wide' : ''}` : ''}`} data-flow-motion={motion}
             data-testid="how-flow">
          <div className="m-flow-stage" ref={stage}>
            <div className="m-flow-intro">
              <span className="eyebrow">How it works</span>
              <h2 id="how-heading">What happens after you press <span className="m-flow-accent">Send?</span></h2>
              <p>Follow your request through Kalillac—from your prompt to your response.</p>
            </div>
            <svg className="m-flow-defs" width="0" height="0" aria-hidden="true" focusable="false">
              <defs>
                <marker id="m-flow-v-head" viewBox="0 0 10 10" refX="17" refY="5" markerWidth="9" markerHeight="9"
                        markerUnits="userSpaceOnUse" orient="auto"><path d="M1 1 9 5 1 9Z" /></marker>
                <marker id="m-flow-fork-head" viewBox="0 0 10 10" refX="8.5" refY="5" markerWidth="8" markerHeight="8"
                        markerUnits="userSpaceOnUse" orient="auto"><path d="M1 1 9 5 1 9Z" /></marker>
              </defs>
            </svg>
            {wires && (
              <svg className="m-flow-wires" width={wires.w} height={wires.h} viewBox={`0 0 ${wires.w} ${wires.h}`}
                   aria-hidden="true" focusable="false">
                <defs>
                  <marker id="m-flow-head" viewBox="0 0 10 10" refX="8.5" refY="5" markerWidth="9" markerHeight="9"
                          markerUnits="userSpaceOnUse" orient="auto"><path d="M1 1 9 5 1 9Z" /></marker>
                  <marker id="m-flow-head-soft" viewBox="0 0 10 10" refX="8.5" refY="5" markerWidth="9" markerHeight="9"
                          markerUnits="userSpaceOnUse" orient="auto"><path d="M1 1 9 5 1 9Z" /></marker>
                </defs>
                <g className="m-flow-base">
                  {(['send', 'ask', 'answer', 'deliver'] as const).map((k) => (
                    <path key={k} className={`m-wire m-wire-${k}`} d={wires[k]} markerEnd="url(#m-flow-head)" />))}
                  {(['out', 'back'] as const).map((k) => (
                    <path key={k} className={`m-wire m-wire-branch m-wire-${k}`} d={wires[k]} markerEnd="url(#m-flow-head-soft)" />))}
                </g>
                <g className="m-flow-glow">
                  {(['send', 'out', 'back', 'ask', 'answer', 'deliver'] as const).map((k) => (
                    <path key={k} className={`m-glow m-glow-${k}`} d={wires[k]} pathLength={1} />))}
                </g>
              </svg>
            )}
            <ol className="m-flow-steps">
              <li className="m-flow-step m-flow-prompt">
                <Spine />
                <div className="m-flow-card" data-flow-card="prompt">
                  <span className="m-flow-icon" aria-hidden="true"><MessageSquare size={26} strokeWidth={2} /></span>
                  <div><h3>Your Prompt</h3><p>Ask a question or share a task.</p></div>
                </div>
                <FlowLink secure={secureHere} label={secureHere ? 'HTTPS' : 'Local HTTP'} />
              </li>
              <li className="m-flow-step m-flow-kalillac">
                <Spine head={false} />
                <div className="m-flow-card m-flow-core" data-flow-card="kalillac">
                  <div className="m-flow-lid">
                    <img src="/assets/kalillac-ai-logo-reversed.png" width={688} height={255} alt="" />
                    <h3>Kalillac AI</h3>
                  </div>
                  <ul className="m-flow-checks">
                    {checks.map((c) => <li key={c}><Check size={15} strokeWidth={3} aria-hidden="true" />{c}</li>)}
                  </ul>
                  {offer.accounts && (
                    <p className="m-flow-modes">Quick, Balanced or Deep: the same model with more or less reasoning effort. Deep is part of Premium.</p>)}
                </div>
              </li>
              <li className="m-flow-step m-flow-research">
                <Spine />
                <svg className="m-flow-fork" viewBox="0 0 58 40" width="58" height="40" aria-hidden="true" focusable="false">
                  <path d="M0 9H55" markerEnd="url(#m-flow-fork-head)" /><path d="M58 31H3" markerEnd="url(#m-flow-fork-head)" />
                </svg>
                <div className="m-flow-card m-flow-branch" data-flow-card="research">
                  <span className="m-flow-icon" aria-hidden="true"><Globe size={24} strokeWidth={2} /></span>
                  <div><h3>Web Research <span className="m-flow-when">— When Needed</span></h3>
                    <p>Brave first, with Tavily as a fallback.</p></div>
                </div>
              </li>
              <li className="m-flow-step m-flow-openai">
                <Spine />
                <FlowLink secure label="HTTPS" />
                <div className="m-flow-card" data-flow-card="openai">
                  <span className="m-flow-icon" aria-hidden="true"><Sparkles size={26} strokeWidth={2} /></span>
                  <div><h3>OpenAI</h3>
                    <p>The AI provider. When an AI answer is needed, it processes the input Kalillac sends and generates the response.</p></div>
                </div>
              </li>
              <li className="m-flow-step m-flow-return">
                <Spine />
                <div className="m-flow-card m-flow-back" data-flow-card="back">
                  <span className="m-flow-icon" aria-hidden="true"><CornerDownLeft size={20} strokeWidth={2.2} /></span>
                  <div><h3>Back through Kalillac</h3><p>Kalillac receives the AI’s answer and returns it to you.</p></div>
                </div>
              </li>
              <li className="m-flow-step m-flow-response">
                <div className="m-flow-card m-flow-answer" data-flow-card="response">
                  <span className="m-flow-icon" aria-hidden="true"><MessageSquareText size={26} strokeWidth={2} /></span>
                  <div><h3>Your Response</h3><p>A complete answer with sources when available.</p></div>
                </div>
              </li>
            </ol>
            <p className="m-flow-note">
              <span className="m-flow-shield" aria-hidden="true"><ShieldCheck size={22} strokeWidth={2} /></span>
              <span><strong>Encrypted connections.</strong> HTTPS encrypts these connections in transit.
                {!secureHere && ' This local preview uses plain HTTP.'} Learn more in our{' '}
                <Link href="/privacy" data-testid="link-how-privacy">Privacy Policy</Link>.</span>
            </p>
          </div>
        </div>
      </div>
    </section>
  );
}

/* One plain statement of what is kept, where and for how long -- the only privacy section on the page. Temporary
   chat (with or without an account), saved Spaces, account files and the providers are told apart; the full detail
   is on the Privacy page. */
export const MEMORY_SENTENCE = 'Temporary session data can remain in server memory until capacity limits or a restart clear it.';

export function TrustSection({ offer }: { offer: Offer }) {
  const items: { key: string; icon: typeof Folder; title: string; text: ReactNode }[] = [
    { key: 'temporary', icon: MessageSquareMore, title: 'Temporary chat sessions',
      text: <>{offer.accounts ? 'Use Kalillac with or without an account. ' : 'No account needed. '}A temporary conversation isn’t saved to an account. Refreshing or leaving ends your browser’s access to it; that is not immediate deletion. {MEMORY_SENTENCE}</> },
    ...(offer.accounts ? [{ key: 'spaces', icon: Layers, title: 'Saved Spaces',
      text: 'Conversations you start in a Space are saved to your account until you delete them.' }] : []),
    ...(offer.files ? [{ key: 'files', icon: Folder, title: 'Your files (30 days)',
      text: 'Files you upload and documents Kalillac creates are available in your account for 30 days, including files from temporary conversations. You can delete them sooner in My Files; after the availability period ends, a scheduled cleanup removes them from storage.' }] : []),
    { key: 'providers', icon: Webhook, title: 'Who powers Kalillac',
      text: <>OpenAI generates answers{offer.files ? ', including from files you attach' : ''}. When a search is needed, relevant query text goes to Brave or Tavily. Each handles what it receives under its own policies.</> },
  ];
  return (
    <section className="m-trust" id="privacy" aria-labelledby="trust-heading" data-testid="section-trust">
      <div className="container-wide">
        <div className="m-trust-panel">
          <svg className="m-trust-lines" viewBox="0 0 1200 500" preserveAspectRatio="none" aria-hidden="true" focusable="false">
            <path d="M260 520 C 480 380, 760 470, 1000 400 S 1180 300, 1240 280" />
            <path d="M780 -20 C 900 60, 1060 30, 1240 0" />
          </svg>
          <div className="m-trust-intro">
            <span className="m-shield" aria-hidden="true"><ShieldCheck size={52} strokeWidth={1.6} /></span>
            <h2 id="trust-heading"><span className="m-trust-line">Your data.</span>{' '}<span className="m-trust-line m-trust-accent">Your choice.</span></h2>
            <p>A clear look at what Kalillac keeps, how it’s used and how long it stays.</p>
            <Link href="/privacy" className="m-button m-button-primary m-trust-button" data-testid="link-full-privacy">
              <FileText size={20} aria-hidden="true" />Read the Privacy Policy <ArrowRight size={18} aria-hidden="true" /></Link>
          </div>
          <ul className={`m-trust-list m-trust-${items.length}`}>
            {items.map(({ key, icon: Icon, title, text }) => (
              <li key={key} data-testid={`trust-${key}`}><span className="m-trust-icon" aria-hidden="true"><Icon size={26} strokeWidth={1.8} /></span>
                <div className="m-trust-copy"><h3>{title}</h3><p>{text}</p></div></li>))}
          </ul>
        </div>
      </div>
    </section>
  );
}

export function ClosingAction({ offer, viewer }: { offer: Offer; viewer: Viewer }) {
  const customer = viewer.kind === 'customer';
  return (
    <section className="m-closing" aria-labelledby="closing-heading" data-testid="section-closing">
      <div className="container-wide">
        <div className="m-closing-panel">
          <svg className="m-closing-lines" viewBox="0 0 1200 220" preserveAspectRatio="none" aria-hidden="true" focusable="false">
            <path d="M-20 170 C 260 60, 520 250, 820 120 S 1140 40, 1240 90" />
            <path d="M-20 200 C 300 110, 560 260, 860 150 S 1160 80, 1240 130" />
          </svg>
          <h2 id="closing-heading">Ready to try Kalillac AI?</h2>
          <p>{customer ? 'Start a temporary chat now, or continue your saved conversations in My Spaces.'
            : offer.accounts ? 'Start a private session now, or create a free account to save new conversations in Spaces.'
            : 'Start a private session now. No account required.'}</p>
          <div className="m-closing-actions">
            <a href={offer.chatHref} className="m-button m-button-light" data-testid="link-closing-chat"><MessageSquare size={18} aria-hidden="true" />Open chat</a>
            {offer.accounts && (customer
              ? <a href={offer.spacesHref} className="m-button m-button-ghost" data-testid="link-spaces-closing"><Layers size={18} aria-hidden="true" />My Spaces</a>
              : <Link href={offer.createHref} className="m-button m-button-ghost" data-account-pending={viewer.kind === 'pending' || undefined} data-testid="link-create-account-closing"><UserRound size={18} aria-hidden="true" />Create an account</Link>)}
          </div>
        </div>
      </div>
    </section>
  );
}
