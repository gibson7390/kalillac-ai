import { type ReactNode } from 'react';
import { ArrowRight, Check, CloudUpload, Crown, FileText, Folder, FolderOpen, Infinity as InfinityIcon, Layers,
  MessageSquare, MessageSquareMore, ShieldCheck, Sparkles, UserPlus, UserRound, Webhook } from 'lucide-react';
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

export function HowItWorks({ offer }: { offer: Offer }) {
  const steps = [
    { icon: MessageSquare, title: 'Ask anything', text: offer.files
      ? 'Start with a question, an idea, a document or a programming problem.'
      : 'Start with a question, an idea, a draft or a programming problem.' },
    { icon: Layers, title: 'Kalillac gets to work', text: 'Research, write, analyze, learn or create, using powerful AI tools.' },
    { icon: Check, title: 'Use your results', text: offer.files
      ? 'Put your answers, code and documents to work right away.'
      : 'Put your answers and code to work right away.' },
  ];
  return (
    <section className="m-how" id="how-it-works" aria-labelledby="how-heading" data-testid="section-how">
      <svg className="m-how-wave" viewBox="0 0 1440 120" preserveAspectRatio="none" aria-hidden="true" focusable="false">
        <path d="M0 70 C 240 20, 520 110, 820 70 S 1260 20, 1440 60 L 1440 120 L 0 120 Z" />
      </svg>
      <div className="container-wide m-how-grid">
        <div className="m-how-intro">
          <span className="eyebrow">How it works</span>
          <h2 id="how-heading">Get started in three simple steps.</h2>
          <p>From a question to a result in minutes, with nothing to set up.</p>
        </div>
        <ol className="m-steps">
          {steps.map(({ icon: Icon, title, text }, index) => (
            <li key={title} className="m-step" data-step={index + 1}>
              <span className="m-step-top" aria-hidden="true">
                <span className="m-step-icon"><Icon size={30} strokeWidth={2} /></span>
                <span className="m-step-rule" />
                <span className="m-step-number">{String(index + 1).padStart(2, '0')}</span>
              </span>
              <h3>{title}</h3>
              <p>{text}</p>
            </li>))}
        </ol>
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
