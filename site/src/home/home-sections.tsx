import { type ReactNode } from 'react';
import { ArrowRight, Check, Clock, FolderOpen, Layers, MessageSquare, ShieldCheck, Sparkles, UserRound } from 'lucide-react';
import { Link } from 'wouter';
import { SampleGallery } from './document-showcase';

/* The homepage below the composer (App.tsx assembles it). What a deployment offers decides what is said: `accounts`
   and `files` are the page's own marks (data-kalillac-accounts / data-kalillac-files, read once in App.tsx), so a
   deployment without them names neither. Plan facts beyond these (prices, limits, which reasoning modes) live on the
   Premium page, which reads them from the server: nothing here states an amount or a limit it cannot check. */
export type Offer = { accounts: boolean; files: boolean; premiumHref: string; createHref: string; chatHref: string;
  billingHref: string; spacesHref: string };
/* Who the page is speaking to (App.tsx, from customer-session.ts). 'pending': the server has not answered yet, so
   nothing account-related is claimed. A customer's plan is 'checking' until the entitlement answers. This decides
   only what is offered; the server decides what an account may do. */
export type Viewer = { kind: 'pending' | 'visitor' } | { kind: 'customer'; plan: 'checking' | 'free' | 'paid' | 'unresolved' };

function Ticks({ items }: { items: ReactNode[] }) {
  return <ul className="m-ticks">{items.map((item, index) => <li key={index}><Check size={16} strokeWidth={2.6} aria-hidden="true" />{item}</li>)}</ul>;
}

/* What each way of using Kalillac includes, side by side. Only what the code enforces: temporary chat for everyone,
   Spaces for any signed-in account (no paid gate), files for Premium (the file service's paid tier). */
function PlanComparison({ offer, viewer }: { offer: Offer; viewer: Viewer }) {
  const yours = viewer.kind === 'customer' ? (viewer.plan === 'free' ? 'free' : viewer.plan === 'paid' ? 'premium' : null) : null;
  const plans: { key: string; name: string; line: string; items: ReactNode[]; highlight?: boolean }[] = [
    { key: 'none', name: 'Without an account', line: 'Start right away.', items: [
      'Temporary chat', 'Research, writing, code and learning', 'Current web search with sources'] },
    { key: 'free', name: 'Free account', line: 'Keep the work you choose to save.', items: [
      'Everything without an account', 'Spaces that save conversations by project', 'Temporary chat whenever you want it'] },
    { key: 'premium', name: 'Kalillac Premium', line: offer.files ? 'Real files, made and read for you.' : 'More for demanding work.', highlight: true,
      items: [
        'Everything in a free account',
        ...(offer.files ? ['Create Word, Excel, PowerPoint and PDF files', 'Upload files for summaries, analysis and revisions'] : []),
        <Link key="more" href={offer.premiumHref} className="m-inline-link" data-testid="link-plans-premium">The full list is on the Premium page</Link>,
      ] },
  ];
  return (
    <div className="m-plans" data-testid="plan-comparison">
      <h3 className="m-plans-title">Three ways to use Kalillac</h3>
      <ol className="m-plans-list">
        {plans.map(plan => (
          <li key={plan.key} className={`m-plan${plan.highlight ? ' m-plan-highlight' : ''}`} data-testid={`plan-${plan.key}`}
            aria-current={yours === plan.key || undefined}>
            <p className="m-plan-name">{plan.name}{yours === plan.key && <span className="m-plan-yours" data-testid="plan-yours">Your plan</span>}</p>
            <p className="m-plan-line">{plan.line}</p>
            <Ticks items={plan.items} />
          </li>))}
      </ol>
    </div>
  );
}

export function PremiumSection({ offer, viewer }: { offer: Offer; viewer: Viewer }) {
  const benefits: ReactNode[] = offer.files
    ? ['Create Word, Excel, PowerPoint and PDF documents', 'Upload your own files for summaries, analysis and revisions',
       'Download them from the chat or My Files, available for 30 days', 'Everything in a free account, including Spaces']
    : ['Everything in a free account, including Spaces', 'More for demanding work, as the Premium page lists'];
  const plan = viewer.kind === 'customer' ? viewer.plan : null;
  // Nothing about the visitor's plan is said until the server has said it.
  const pending = viewer.kind === 'pending' || plan === 'checking';
  const member = plan === 'paid';
  const heading = member ? <>You’re on <span className="m-accent">Kalillac Premium</span></>
    : plan === 'unresolved' ? <span className="m-accent">Kalillac Premium</span>
    : <>Upgrade to <span className="m-accent">Kalillac Premium</span></>;
  const lead = member
    ? (offer.files ? 'Your plan includes real files: documents Kalillac creates for you, and files you bring to it.'
      : 'Your account is on Kalillac Premium. The Premium page lists exactly what it includes.')
    : offer.files ? 'Do more with real files: documents Kalillac creates for you, and files you bring to it.'
    : 'Premium adds more to a Kalillac account. The Premium page lists exactly what it includes.';
  const action = member
    ? <Link href={offer.billingHref} className="m-button m-button-primary" data-testid="link-home-manage">Manage your subscription <ArrowRight size={18} aria-hidden="true" /></Link>
    : <Link href={offer.premiumHref} className="m-button m-button-primary" data-account-pending={pending || undefined} data-testid="link-home-premium">
        {plan === 'free' ? 'Upgrade to Premium' : 'See what Premium includes'} <ArrowRight size={18} aria-hidden="true" /></Link>;
  return (
    <section className="m-premium" id="premium" aria-labelledby="premium-heading" data-testid="section-premium">
      <div className="container-wide">
        <div className={`m-premium-panel${offer.files ? '' : ' m-premium-panel-plain'}`}>
          <div className="m-premium-copy">
            <div className="m-premium-lead" data-account-pending={pending || undefined} data-testid="premium-lead">
              <span className="m-crown" aria-hidden="true"><Sparkles size={22} strokeWidth={2} /></span>
              <h2 id="premium-heading">{heading}</h2>
              <p>{lead}</p>
            </div>
            <div className="m-premium-points">
              <Ticks items={benefits} />
              {action}
            </div>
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
      ? 'Type a question, paste a draft or code, or attach a file with Premium.'
      : 'Type a question, paste a draft or code, or describe the task.' },
    { icon: Layers, title: 'Kalillac works on it', text: offer.files
      ? 'It researches the current web, writes, analyzes or codes, and with Premium builds the document.'
      : 'It researches the current web, writes, analyzes or codes, and shows its sources.' },
    { icon: Check, title: 'Use the result', text: offer.files
      ? 'Copy the answer, download a file you asked for, or start a saved conversation in a Space with an account.'
      : offer.accounts ? 'Copy the answer, or start a saved conversation in a Space with an account.'
      : 'Copy the answer and keep going while your session lasts.' },
  ];
  return (
    <section className="m-how" id="how-it-works" aria-labelledby="how-heading" data-testid="section-how">
      <div className="container-wide m-how-grid">
        <div className="m-how-intro">
          <span className="eyebrow">How it works</span>
          <h2 id="how-heading">Get started in three simple steps.</h2>
          <p>From a question to a result in minutes, with nothing to set up.</p>
        </div>
        <ol className="m-steps">
          {steps.map(({ icon: Icon, title, text }, index) => (
            <li key={title} className="m-step" data-step={index + 1}>
              {index > 0 && <ArrowRight className="m-step-arrow" aria-hidden="true" />}
              <span className="m-step-top" aria-hidden="true"><span className="m-step-number">{index + 1}</span><span className="m-step-icon"><Icon size={20} strokeWidth={2} /></span></span>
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
  const items: { key: string; icon: typeof Clock; title: string; text: ReactNode }[] = [
    { key: 'temporary', icon: Clock, title: offer.accounts ? 'Temporary chat, with or without an account' : 'Temporary chat, no account needed',
      text: <>A temporary conversation isn’t saved to an account. Refreshing or leaving ends your browser’s access to it; that is not immediate deletion. {MEMORY_SENTENCE}</> },
    ...(offer.accounts ? [{ key: 'spaces', icon: Layers, title: 'Saved Spaces, with an account',
      text: 'Conversations you start in a Space are saved to your account until you delete them.' }] : []),
    ...(offer.files ? [{ key: 'files', icon: FolderOpen, title: 'Your files, available for 30 days',
      text: 'Files you upload and documents Kalillac creates are available in your account for 30 days, including files from temporary conversations. You can delete them sooner in My Files; after the availability period ends, a scheduled cleanup removes them from storage.' }] : []),
    { key: 'providers', icon: ShieldCheck, title: 'Who processes what',
      text: <>OpenAI generates answers{offer.files ? ', including from files you attach' : ''}. When a search is needed, relevant query text goes to Brave or Tavily. Each handles what it receives under its own policies.</> },
  ];
  return (
    <section className="m-trust" id="privacy" aria-labelledby="trust-heading" data-testid="section-trust">
      <div className="container-wide">
        <div className="m-trust-panel">
          <div className="m-trust-intro">
            <span className="m-shield" aria-hidden="true"><ShieldCheck size={34} strokeWidth={1.7} /></span>
            <div>
              <h2 id="trust-heading">Your data. Your choice.</h2>
              <p>What Kalillac keeps, where, and for how long, in plain words.</p>
              <Link href="/privacy" className="m-inline-link m-inline-link-dark" data-testid="link-full-privacy">Read the full Privacy Policy <ArrowRight size={16} aria-hidden="true" /></Link>
            </div>
          </div>
          <ul className={`m-trust-list m-trust-${items.length}`}>
            {items.map(({ key, icon: Icon, title, text }) => (
              <li key={key} data-testid={`trust-${key}`}><span className="m-trust-icon" aria-hidden="true"><Icon size={20} strokeWidth={1.9} /></span>
                <h3>{title}</h3><p>{text}</p></li>))}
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
