/* The FAQ's content: one structured list, rendered and searched by faq-page.tsx.

   Every answer states only what the accepted source implements, in the words the product already uses, and what a
   deployment offers decides what is said, exactly as the homepage does: an entry marked `when: 'accounts'` or
   `when: 'files'` appears only on a deployment that carries that mark, and `accounts`/`files` variants replace the
   base answer there. Amounts that the server configures (prices, account allowances, reasoning modes per plan, file
   limits) are never written here: the answers point to the page that reads them from the server.

   The marks say only that accounts or files are offered, not which account capabilities this deployment or this
   account has. Anything else the server decides is described conditionally, true in every supported configuration:
   the registration flow (legacy or email-first), whether adding files needs Premium (KALILLAC_FILES_TIER paid or
   any), an account's Spaces admission, billing, email verification, password reset, the deletion request, security
   settings, saved preferences, reasoning modes and daily account limits.

   Ids are stable link targets (/faq#<id>): never rename one; retire it instead. Category and entry ids share one
   namespace. Answer blocks: a string is a paragraph, a string array is a bulleted list; `[label](href)` is the only
   markup (internal paths, #ids of this page and the support mailto only). See docs/FAQ-CONTENT.md. */

export type Offer = { accounts: boolean; files: boolean };
export type Answer = (string | string[])[];
export type When = 'accounts' | 'files';
export type Entry = { id: string; question: string; answer: Answer; accounts?: Answer; files?: Answer; when?: When;
  keywords?: string };
export type Category = { id: string; title: string; summary: string; entries: Entry[];
  /* Said when none of its entries is offered here (a deployment without accounts or files). */
  unavailable?: string };

export const FAQ_REVIEWED = 'Last reviewed: December 9, 2026';

export const FAQ: Category[] = [
  {
    id: 'getting-started', title: 'Getting started', summary: 'What Kalillac is and how to begin.',
    entries: [
      { id: 'what-is-kalillac', question: 'What is Kalillac AI?',
        answer: ['Kalillac AI is an AI assistant for questions, research, writing, coding and learning. When a question needs current information, it can search the web and include links to its sources.'],
        keywords: 'about assistant chatbot' },
      { id: 'how-to-start', question: 'How do I start?',
        answer: ['[Open the chat](/app/) and type your message, or type it on the [homepage](/) and press Send. You don’t need an account.'],
        accounts: ['[Open the chat](/app/) and type your message, or type it on the [homepage](/) and press Send. You don’t need an account: temporary chat works without one. With an account that can use [My Spaces](#my-spaces), your conversations can also be saved.'],
        keywords: 'begin first message open' },
      { id: 'is-it-free', question: 'Is Kalillac free?',
        answer: ['Yes. Temporary chat is free to use, with a [daily response allowance](#limits-without-account).'],
        accounts: ['Temporary chat is free to use, within the [usage limits](#usage-limits). If you have a Kalillac account, its Free plan costs nothing; [Kalillac Premium](#free-and-premium) is a paid membership with more included.'],
        keywords: 'cost price pay' },
      { id: 'who-can-use', question: 'Who can use Kalillac?',
        answer: ['Adults 18 and older. Kalillac doesn’t run a separate age-verification process: using it means you confirm you’re at least 18. See the [Terms](/terms#age).'],
        keywords: 'age minimum children 18' },
      { id: 'accuracy', question: 'Can I rely on the answers?',
        answer: ['Answers can be wrong, incomplete or out of date, even when they sound confident. Check important information before you act on it, especially for health, legal, financial or safety decisions. Kalillac is not a substitute for a qualified professional.'],
        keywords: 'mistakes wrong accurate trust verify hallucination' },
      { id: 'message-length', question: 'How long can a message be?',
        answer: ['Up to 4,000 characters. A very long conversation can also reach its limit; the chat then asks you to start a new one.'],
        keywords: 'characters limit size long' },
      { id: 'web-search', question: 'Does Kalillac search the web?',
        answer: ['When a question needs current information, Kalillac can search the web and show source links in its answer. Not every message uses a search.',
          'Search text goes to Brave Search; Tavily can be used as a fallback or to check the evidence. In temporary chat, each conversation can make up to five searches in any ten minutes. A search can fail or leave something unverified.'],
        accounts: ['When a question needs current information, Kalillac can search the web and show source links in its answer. Not every message uses a search.',
          'Search text goes to Brave Search; Tavily can be used as a fallback or to check the evidence. A search can fail or leave something unverified.',
          'In temporary chat, each conversation can make up to five searches in any ten minutes. In Spaces, the limit belongs to your account: its Space conversations share up to five searches in any ten minutes, so starting another Space conversation doesn’t add searches.'],
        keywords: 'internet current news sources brave tavily' },
    ],
  },
  {
    id: 'accounts-and-memberships', title: 'Accounts and memberships', summary: 'Accounts, the Free plan and Kalillac Premium.',
    entries: [
      { id: 'need-an-account', question: 'Do I need an account?',
        answer: ['No. Temporary chat works without an account.'],
        accounts: ['No. Temporary chat works without an account. An account that can use My Spaces saves conversations there by project, and Kalillac Premium is the paid membership.'],
        keywords: 'sign up register' },
      { id: 'create-an-account', when: 'accounts', question: 'How do I create an account?',
        answer: ['Where this service accepts new accounts, [Create account](/account/create) shows the steps. Depending on how this service is set up, you either enter your email address and choose a password straight away, or Kalillac first emails you a link and you choose your password after opening it. When creating an account isn’t available, that page says so.'],
        keywords: 'sign up register email password new' },
      { id: 'sign-in-keeps-conversation', when: 'accounts', question: 'Does signing in save the conversation I have open?',
        answer: ['No. Signing in doesn’t attach the conversation you already have open, and temporary chat stays available. Only conversations you start in a Space are saved to your account.'],
        keywords: 'attach move temporary sign in' },
      { id: 'free-and-premium', when: 'accounts', question: 'What’s the difference between Free and Premium?',
        answer: ['A free account includes temporary chat, and My Spaces where your account can use them. Kalillac Premium adds more for demanding work. The [Premium page](/account/premium) shows what each plan includes on this service, from its current settings.'],
        files: ['A free account includes temporary chat, and My Spaces where your account can use them. Kalillac Premium adds more for demanding work. The [Premium page](/account/premium) shows what each plan includes on this service, including [which plans can use files](#documents-plan).'],
        keywords: 'plans compare paid membership tier' },
      { id: 'verify-email', when: 'accounts', question: 'Why should I verify my email address?',
        answer: ['Where this service offers it, verification confirms you can receive email at your account address. If your address isn’t verified, [Plan & billing](/account/billing) asks you to verify it before you upgrade. Verifying doesn’t sign you in or change your password, and a verification link expires after 24 hours.'],
        keywords: 'confirm verification link' },
      { id: 'forgot-password', when: 'accounts', question: 'I forgot my password. What do I do?',
        answer: ['Use [Reset your password](/account/recovery). If password reset isn’t available on this service right now, that page says so. Reset links work once and expire after 30 minutes. For privacy, Kalillac never confirms whether an address has an account.',
          'After a reset, every device signed in to the account is signed out, and you sign in with the new password.'],
        keywords: 'reset recover lost password' },
    ],
  },
  {
    id: 'temporary-conversations', title: 'Temporary conversations', summary: 'Chats that aren’t saved to an account.',
    entries: [
      { id: 'what-is-temporary', question: 'What is a temporary conversation?',
        answer: ['A conversation that isn’t saved to an account. The chat keeps it in the open page. Refreshing or closing the page ends your browser’s access to it, and a new page starts a new, empty conversation.',
          'That isn’t immediate deletion: temporary session data, such as facts you asked Kalillac to remember, can remain in server memory until capacity limits or a restart clear it.'],
        keywords: 'temporary chat session refresh close' },
      { id: 'end-and-erase', question: 'What does End & erase do?',
        answer: ['It ends the conversation on demand. It clears the conversation and any unsent draft from the page and asks Kalillac to remove that conversation’s temporary server-memory entry. If the page can’t confirm this, it says so and offers to try again.',
          'It doesn’t take back what was already sent to OpenAI, Brave or Tavily, and it isn’t a secure wipe. The [Privacy page](/privacy#session-state) explains what it doesn’t erase.'],
        keywords: 'end erase delete clear stop' },
      { id: 'remember-facts', question: 'Can Kalillac remember things during a conversation?',
        answer: ['Yes, within a temporary conversation: facts you explicitly ask it to remember are kept as short entries for that session, up to 50, and end with it.'],
        keywords: 'memory remember facts' },
      { id: 'chat-history', question: 'Does Kalillac keep my chat history?',
        answer: ['Kalillac doesn’t save temporary conversations as chat history in its own database, and it keeps no history across visits. The companies that process a request handle it under their own policies: see [Who processes my messages?](#who-processes-messages)'],
        accounts: ['Kalillac doesn’t save temporary conversations as chat history in its own database. Conversations you start in a Space, where your account can use Spaces, are saved to your account until you delete them. The companies that process a request handle it under their own policies: see [Who processes my messages?](#who-processes-messages)'],
        keywords: 'history saved transcript archive' },
      { id: 'temporary-when-signed-in', when: 'accounts', question: 'Can I use temporary chat while signed in?',
        answer: ['Yes. Temporary chat is available with or without an account. Opening a Space conversation replaces the temporary conversation on the screen; the temporary conversation isn’t moved into the Space or saved.'],
        keywords: 'signed in account temporary' },
    ],
  },
  {
    id: 'my-spaces', title: 'My Spaces', summary: 'Saved conversations, organized by project.',
    unavailable: 'My Spaces are part of a Kalillac account, and accounts aren’t offered on this service right now.',
    entries: [
      { id: 'what-are-spaces', when: 'accounts', question: 'What are Spaces?',
        answer: ['Spaces keep a project’s conversations together and save them to your account. Each Space can have its own instructions. Spaces may not be available to every account. When yours can use them, My Spaces appears in the chat.'],
        keywords: 'projects folders saved instructions' },
      { id: 'spaces-plan', when: 'accounts', question: 'Do I need Premium for Spaces?',
        answer: ['No. Whether your account can use Spaces doesn’t depend on Free or Premium. Spaces may not be available to every account. When yours can use them, My Spaces appears in the chat.'],
        keywords: 'free premium plan' },
      { id: 'when-saved', when: 'accounts', question: 'When is a Space conversation saved?',
        answer: ['After each answer. The Space bar shows when it’s saved, and you can come back to the conversation any time.'],
        keywords: 'save automatically sync' },
      { id: 'move-into-space', when: 'accounts', question: 'Can I move a temporary conversation into a Space?',
        answer: ['No. Opening a Space conversation replaces the temporary conversation on the screen. The temporary conversation isn’t moved into the Space or saved.'],
        keywords: 'move copy temporary' },
      { id: 'delete-space', when: 'accounts', question: 'How do I rename or delete a Space or a conversation?',
        answer: ['In the chat, open My Spaces. Each Space and conversation has Rename and Delete. Deleting a Space deletes all of its conversations, and deleting can’t be undone.'],
        keywords: 'remove rename manage' },
    ],
  },
  {
    id: 'reasoning-modes', title: 'Reasoning modes', summary: 'Quick, Balanced and Deep.',
    entries: [
      { id: 'what-are-modes', question: 'What are reasoning modes?',
        answer: ['When the chat shows a Reasoning control, you can choose how much reasoning effort an answer uses:',
          ['Quick prioritizes speed for straightforward questions and everyday tasks.',
            'Balanced is a practical balance between response speed and reasoning effort.',
            'Deep uses additional reasoning effort for demanding work with multiple steps, complex programming, mathematical reasoning and detailed analysis.'],
          'Every mode uses the same assistant and model: a mode changes only how much reasoning the model is asked for.'],
        keywords: 'quick balanced deep effort thinking' },
      { id: 'which-modes', question: 'Which modes can I use?',
        answer: ['The chat shows the modes available to you.'],
        accounts: ['The chat shows the modes available to you. Some modes can be part of Kalillac Premium; the [Premium page](/account/premium) lists which modes each plan includes.'],
        keywords: 'available plan premium free' },
      { id: 'mode-not-included', question: 'What happens if I choose a mode that isn’t available to me?',
        answer: ['Your message always uses the mode shown as selected. A mode that isn’t available is refused, never silently swapped for another.'],
        keywords: 'unavailable refused downgrade' },
      { id: 'default-mode', when: 'accounts', question: 'Can I choose a default mode?',
        answer: ['Where your account’s [Personalization](/account/personalization) section shows Default reasoning, choose a mode there. New conversations start with it.'],
        keywords: 'default preference setting' },
    ],
  },
  {
    id: 'personalization', title: 'Personalization', summary: 'Your name, answer length and appearance.',
    entries: [
      { id: 'display-name', when: 'accounts', question: 'How do I change the name Kalillac greets me with?',
        answer: ['Add or change your display name in [Personalization](/account/personalization). It isn’t public and isn’t used to sign in.'],
        keywords: 'name greeting profile' },
      { id: 'response-length', when: 'accounts', question: 'Can I choose how long answers are?',
        answer: ['Where your account’s [Personalization](/account/personalization) section shows Response length, choose Concise, Standard or Detailed. It’s saved to your account and follows you to every device you sign in to.'],
        files: ['Where your account’s [Personalization](/account/personalization) section shows Response length, choose Concise, Standard or Detailed. It’s saved to your account and follows you to every device you sign in to. Documents Kalillac creates don’t follow this setting.'],
        keywords: 'concise standard detailed short long answers' },
      { id: 'appearance', question: 'How do I switch between Light and Dark?',
        answer: ['Use Appearance at the bottom of any page or in the chat. Light and Dark are remembered in this browser only; System follows your device and removes that choice.'],
        accounts: ['Use Appearance at the bottom of any page, in the chat, or in [Personalization](/account/personalization). Light and Dark are remembered in this browser only, not in your account, so another browser can look different. System follows your device and removes that choice.'],
        keywords: 'dark mode light theme colors system' },
    ],
  },
  {
    id: 'documents', title: 'Uploaded and generated documents', summary: 'Files Kalillac creates and files you bring to it.',
    unavailable: 'Creating and uploading files isn’t offered on this service right now.',
    entries: [
      { id: 'create-documents', when: 'files', question: 'Can Kalillac create documents?',
        answer: ['Yes, for a signed-in account whose plan includes files: [which plans do](#documents-plan) depends on this service. Ask for a file in the chat, or choose one from the + menu, and Kalillac creates it for you to download: Word, Excel, PowerPoint and PDF. The [Premium page](/account/premium) lists every format.'],
        keywords: 'word excel powerpoint pdf docx xlsx pptx generate make' },
      { id: 'upload-files', when: 'files', question: 'Can I upload my own files?',
        answer: ['Yes, for a signed-in account whose plan includes files: [which plans do](#documents-plan) depends on this service. Attach a file to a message and ask Kalillac to summarize, analyze or revise it. The [Premium page](/account/premium) lists the supported file types and the size limit for each file.'],
        keywords: 'attach upload analyze summarize revise' },
      { id: 'documents-plan', when: 'files', question: 'Can I use files with a free account?',
        answer: ['It depends on this service: creating and uploading files is either part of Kalillac Premium or included with every account, and the [Premium page](/account/premium) shows which. With any account you can list, download and delete the files already in [My Files](/account/files).'],
        keywords: 'free premium plan' },
      { id: 'who-processes-files', when: 'files', question: 'Who processes my files?',
        answer: ['When Kalillac works with a file, the relevant content of that file is sent to OpenAI so the model can answer. The file itself is kept in your account, as [My Files](#where-are-my-files) describes.'],
        keywords: 'privacy openai content' },
      { id: 'check-documents', when: 'files', question: 'Should I check the documents Kalillac creates?',
        answer: ['Yes. Like any answer, a created document can contain mistakes. Review it before you send, publish or rely on it.'],
        keywords: 'mistakes review accuracy' },
    ],
  },
  {
    id: 'my-files', title: 'My Files and file availability', summary: 'Where files are kept, and for how long.',
    unavailable: 'My Files is part of a Kalillac account with files, and that isn’t offered on this service right now.',
    entries: [
      { id: 'where-are-my-files', when: 'files', question: 'Where are my files?',
        answer: ['In [My Files](/account/files) in your account. Files you attach and documents Kalillac creates are kept there, even when the conversation was temporary.'],
        keywords: 'find download location' },
      { id: 'how-long-files', when: 'files', question: 'How long are my files available?',
        answer: ['Each file is available for 30 days after it’s stored, and you can delete it sooner. When a file’s 30 days end, it can no longer be downloaded or used, but it isn’t removed at that moment: a later scheduled cleanup removes it from storage, so it can remain stored for a time after it stops being available.',
          'When you delete a file yourself, it’s deleted from storage at once. These periods describe Kalillac’s file storage; they aren’t a promise to erase every copy, such as a backup.'],
        keywords: 'availability 30 days expire retention' },
      { id: 'expired-file', when: 'files', question: 'Why can’t I open an older file?',
        answer: ['Its 30-day availability period has ended. An expired file can’t be downloaded any more, but you can still delete it from My Files.'],
        keywords: 'expired unavailable download' },
      { id: 'delete-file', when: 'files', question: 'How do I delete a file?',
        answer: ['In [My Files](/account/files), choose Delete beside the file and confirm. It’s deleted at once.'],
        keywords: 'remove delete' },
      { id: 'storage-space', when: 'files', question: 'Is there a storage limit?',
        answer: ['Yes. My Files shows how much storage your account uses and how much is left. The [Premium page](/account/premium) lists the current storage allowance.'],
        keywords: 'storage quota space full' },
    ],
  },
  {
    id: 'usage-limits', title: 'Usage limits', summary: 'Daily allowances and other limits.',
    entries: [
      { id: 'limits-without-account', question: 'How many responses can I get without an account?',
        answer: ['Currently 10 successful responses per browser per UTC day. The count uses one strictly necessary cookie with a random value; clearing that cookie gives the browser a new value. See the [Privacy page](/privacy#visitor-cookie).'],
        keywords: 'daily allowance free 10 responses cookie' },
      { id: 'limits-with-account', when: 'accounts', question: 'What are the limits with an account?',
        answer: ['Where this service sets daily limits for accounts, they reset at 12:00 AM UTC: the [Premium page](/account/premium) shows the current daily responses for Free and Premium, and [Plan & billing](/account/billing) shows what you’ve used today. Other limits apply to everyone, such as the [web search limit](#search-limit).'],
        keywords: 'daily message processing allowance account' },
      { id: 'limit-reset', question: 'When do daily limits reset?',
        answer: ['At the start of each UTC day (12:00 AM UTC).'],
        keywords: 'reset midnight utc time' },
      { id: 'search-limit', question: 'Is web search limited?',
        answer: ['Yes. In temporary chat, each conversation can make up to five searches in any ten minutes. The limit belongs to that conversation.'],
        accounts: ['Yes. In temporary chat, each conversation can make up to five searches in any ten minutes. In Spaces, the limit belongs to your account: its Space conversations share up to five searches in any ten minutes, so starting another Space conversation doesn’t add searches.'],
        keywords: 'search five ten minutes' },
      { id: 'processing-limit', question: 'What does “needed more processing than Kalillac allows” mean?',
        answer: ['One message has a processing limit. Try simplifying the request or splitting it into smaller messages.'],
        keywords: 'processing limit too much error' },
    ],
  },
  {
    id: 'billing', title: 'Billing and subscriptions', summary: 'Premium, payments and cancelling.',
    entries: [
      { id: 'paid-plans', question: 'Is there a paid plan?',
        answer: ['Kalillac Premium is a paid membership for Kalillac accounts; the [Premium billing terms](/premium-terms) describe how it’s billed. A voluntary Buy Me a Coffee link also supports development; it isn’t a subscription and doesn’t buy extra features or priority access. See the [Terms](/terms#support).'],
        accounts: ['Yes: Kalillac Premium, a paid membership. The [Premium page](/account/premium) shows what it includes, and the [Premium billing terms](/premium-terms) describe renewal and cancelling. If billing isn’t available on this service right now, [Plan & billing](/account/billing) says so.'],
        keywords: 'premium paid subscription coffee' },
      { id: 'premium-price', when: 'accounts', question: 'How much does Premium cost?',
        answer: ['Upgrading opens Stripe’s secure checkout, which shows the price before you pay.'],
        keywords: 'price cost pay' },
      { id: 'upgrade', when: 'accounts', question: 'How do I upgrade to Premium?',
        answer: ['Where [Plan & billing](/account/billing) offers it, choose Upgrade to Kalillac Premium. If this service asks for a verified email address and yours isn’t verified yet, Plan & billing asks you to verify it first. Payment happens on Stripe’s checkout, and Premium is added once Stripe confirms the payment, usually within a few minutes.'],
        keywords: 'upgrade buy subscribe checkout' },
      { id: 'cancel', when: 'accounts', question: 'How do I cancel or change how I pay?',
        answer: ['In [Plan & billing](/account/billing), use Manage billing. Your membership renews automatically at the end of each billing period until you cancel. Cancelling takes effect at the end of the current paid period: you keep Premium until then, and Plan & billing shows when it ends. The [Premium billing terms](/premium-terms) have the details.'],
        keywords: 'cancel stop renewal card payment method manage' },
      { id: 'payment-details', when: 'accounts', question: 'Does Kalillac store my card details?',
        answer: ['Payments are handled by Stripe: you enter card details on Stripe’s checkout, not on Kalillac’s pages. Your account keeps your plan and its billing status.'],
        keywords: 'card payment stripe security' },
      { id: 'deletion-and-billing', when: 'accounts', question: 'Does deleting my account cancel Premium?',
        answer: ['No, and an account can’t be deleted while Premium can still charge: a deletion request is refused until it’s cancelled. Cancel it first in [Plan & billing](/account/billing); once it’s set to end, you can request deletion.'],
        keywords: 'delete account cancel billing' },
    ],
  },
  {
    id: 'privacy-and-data', title: 'Privacy and data', summary: 'What Kalillac keeps, and who processes what.',
    entries: [
      { id: 'what-is-kept', question: 'What does Kalillac keep about me?',
        answer: ['Temporary chat doesn’t ask for your name or email address, and Kalillac doesn’t save temporary chats as persistent conversations. Without an account, it keeps a daily allowance record and short-lived temporary session data. The [Privacy page](/privacy) has the details, including what an account keeps.'],
        files: ['Your account keeps your sign-in email, your password in hashed form, display name and preferences, your plan and its billing status, daily usage counts, support requests you send, the conversations you keep in My Spaces, and files you attach or Kalillac creates. Temporary chats aren’t saved to your account, but a file from a temporary chat is.',
          'Each file is available for 30 days. When a file’s 30 days end, it can no longer be downloaded or used, but it isn’t removed at that moment: a later scheduled cleanup removes it from storage, so it can remain stored for a time after it stops being available. [How long are my files available?](#how-long-files) explains more. The [Privacy page](/privacy) and [Privacy & data](/account/privacy) have the details.'],
        accounts: ['Your account keeps your sign-in email, your password in hashed form, display name and preferences, your plan and its billing status, daily usage counts, support requests you send, and the conversations you keep in My Spaces. Temporary chats aren’t saved to your account. The [Privacy page](/privacy) has the details, and your account’s Privacy & data section lists them where your account has one.'],
        keywords: 'data stored kept retention profile' },
      { id: 'who-processes-messages', question: 'Who processes my messages?',
        answer: [['OpenAI generates the answers; Kalillac doesn’t run its own model.', 'Brave Search, and Tavily as a fallback, receive search text when a search runs.', 'Cloudflare carries traffic to the site and can process request content.', 'DigitalOcean hosts Kalillac’s server.'],
          'Each handles what it receives under its own policies, which Kalillac doesn’t control. Some requests, such as plain arithmetic, are answered by Kalillac’s own code.'],
        accounts: [['OpenAI generates the answers; Kalillac doesn’t run its own model.', 'Brave Search, and Tavily as a fallback, receive search text when a search runs.', 'Cloudflare carries traffic to the site and can process request content.', 'DigitalOcean hosts Kalillac’s server.', 'Stripe handles payments for Premium.', 'Resend sends account emails, such as password reset links.'],
          'Each handles what it receives under its own policies, which Kalillac doesn’t control. Some requests, such as plain arithmetic, are answered by Kalillac’s own code.'],
        keywords: 'openai brave tavily cloudflare digitalocean stripe resend providers third parties' },
      { id: 'training', question: 'Is my conversation used to train AI?',
        answer: ['Kalillac doesn’t run or train a model of its own. OpenAI handles what it receives under its own policies, which Kalillac doesn’t control: see [OpenAI’s policies](https://openai.com/policies/).'],
        keywords: 'training model learn data' },
      { id: 'cookies', question: 'Does Kalillac use cookies or analytics?',
        answer: ['Kalillac uses one strictly necessary cookie to apply the free daily allowance. Its pages include no advertising or browser analytics code. Cloudflare may set its own security cookie when it checks for automated traffic. The [Privacy page](/privacy#browser) lists everything the browser keeps.'],
        accounts: ['Kalillac uses one strictly necessary cookie to apply the free daily allowance, and a sign-in cookie while you’re signed in. Its pages include no advertising or browser analytics code. Cloudflare may set its own security cookie when it checks for automated traffic. The [Privacy page](/privacy#browser) describes what the browser keeps.'],
        keywords: 'cookie tracking advertising analytics' },
      { id: 'delete-account', when: 'accounts', question: 'How do I delete my account?',
        answer: ['If your account’s [Privacy & data](/account/privacy) section offers Request account deletion, choose it and confirm with your password. The account is closed at once: it’s signed out everywhere, can no longer be used to sign in, and the request can’t be undone. If your account doesn’t offer it, [contact Kalillac](#how-to-contact).',
          'Kalillac doesn’t yet erase an account’s data automatically after a deletion request. To ask for erasure, [contact Kalillac](#how-to-contact); erasure requests are handled manually.',
          'While Premium can still charge, a deletion request is refused: [cancel it first](#deletion-and-billing).'],
        keywords: 'delete close remove account' },
    ],
  },
  {
    id: 'security', title: 'Security', summary: 'Protecting your account and your information.',
    entries: [
      { id: 'is-it-secure', question: 'Is Kalillac secure?',
        answer: ['Connections to kalillac.ai use HTTPS. No online service can promise that it’s completely secure, so don’t send passwords, API keys, card numbers or other secrets in a chat. Ordinary use of Kalillac doesn’t need them.'],
        keywords: 'safe secure https protection' },
      { id: 'encryption-in-transit', question: 'Is my connection encrypted?',
        answer: ['Yes, in transit. Cloudflare ends the browser’s HTTPS connection and forwards the request to Kalillac’s server over a separate encrypted connection, so Cloudflare can process request content. Kalillac doesn’t offer end-to-end encryption.'],
        keywords: 'encryption encrypted https tls end-to-end' },
      { id: 'password-rules', when: 'accounts', question: 'What password can I use?',
        answer: ['Any password of 12 to 256 characters. Where your account’s [Security](/account/security) section offers Change password, changing it signs out every other session of your account.'],
        keywords: 'password length change' },
      { id: 'signed-in-devices', when: 'accounts', question: 'How do I sign out of my account on other devices?',
        answer: ['Where your account’s [Security](/account/security) section lists signed-in sessions, choose Sign out other sessions or Sign out everywhere. Changing or resetting your password also signs out the other sessions.'],
        keywords: 'sessions devices sign out logout' },
      { id: 'report-security', question: 'How do I report a security problem?',
        answer: ['Email [contact@arogetech.com](mailto:contact@arogetech.com) with what you found. Please don’t include passwords or other secrets.'],
        keywords: 'vulnerability report bug' },
    ],
  },
  {
    id: 'troubleshooting', title: 'Troubleshooting', summary: 'What the chat’s messages mean, and what to do.',
    entries: [
      { id: 'cannot-reach', question: 'The chat says it couldn’t reach the server.',
        answer: ['Check your internet connection and try again. If it keeps happening, the service may be unavailable for a short time.'],
        keywords: 'connection offline network error' },
      { id: 'busy-unavailable', question: 'The chat says Kalillac is busy or temporarily unavailable.',
        answer: ['Wait a moment and try again. These messages come from Kalillac’s service, not from your device or browser.'],
        keywords: 'busy unavailable error try again' },
      { id: 'took-too-long', question: 'The chat says a request took too long and was stopped.',
        answer: ['Try again, or make the request simpler. Very large tasks can be split into several messages.'],
        keywords: 'timeout slow stopped' },
      { id: 'conversation-too-long', question: 'The chat says the conversation is too long to continue.',
        answer: ['Start a new conversation. A conversation sends its recent turns with each message, and very long ones reach a limit.'],
        keywords: 'long conversation limit new' },
      { id: 'daily-limit-reached', question: 'I’ve reached today’s limit.',
        answer: ['The allowance resets at the start of the next UTC day (12:00 AM UTC). See [Usage limits](#usage-limits).'],
        accounts: ['The allowance resets at the start of the next UTC day (12:00 AM UTC). Where this service sets daily responses for accounts, the [Premium page](/account/premium) shows them for each plan; [Usage limits](#usage-limits) explains the limits.'],
        keywords: 'limit reached daily allowance' },
      { id: 'erase-not-confirmed', question: 'End & erase says it couldn’t confirm.',
        answer: ['Choose Try again. Until Kalillac confirms, its temporary server-memory entry for that conversation can remain until capacity limits or a restart clear it, as with any temporary conversation.'],
        keywords: 'end erase confirm retry' },
      { id: 'account-changed', when: 'accounts', question: 'The chat says the account signed in here changed.',
        answer: ['Another window signed in or out, so the message wasn’t sent to the wrong account. Reload the chat, check which account is shown, and send it again.'],
        keywords: 'account changed window sign out' },
      { id: 'no-email', when: 'accounts', question: 'I didn’t receive a verification or reset email.',
        answer: ['Check your spam or junk folder and that you entered the right address. Reset links expire after 30 minutes and verification links after 24 hours, so you may need to request a new one.'],
        keywords: 'email spam missing link' },
      { id: 'file-failed', when: 'files', question: 'Kalillac couldn’t finish working on a file.',
        answer: ['Try again. If it keeps failing, check that the file is a supported type within the size limit on the [Premium page](/account/premium).'],
        keywords: 'file failed error upload' },
    ],
  },
  {
    id: 'contact-support', title: 'Contacting customer support', summary: 'How to reach a person.',
    entries: [
      { id: 'how-to-contact', question: 'How do I contact Kalillac?',
        answer: ['Email [contact@arogetech.com](mailto:contact@arogetech.com). It helps to include what you were doing, the message the page showed and roughly when it happened. Never include passwords or other secrets.'],
        keywords: 'support help email contact person' },
      { id: 'ask-the-assistant', question: 'Can the chat answer questions about my account?',
        answer: ['The assistant can explain how Kalillac works, but it can be wrong and it can’t look up or change your account. For account or billing questions, email support.'],
        accounts: ['The assistant can explain how Kalillac works, but it can be wrong and it can’t look up or change your account. Your [account page](/account) shows your plan and settings; for anything else, email support.'],
        keywords: 'assistant ai account help' },
    ],
  },
];

/* What a deployment shows: entries it offers, each with the answer for that deployment. */
export function resolveEntry(entry: Entry, offer: Offer): Answer | null {
  if (entry.when === 'accounts' && !offer.accounts) return null;
  if (entry.when === 'files' && !offer.files) return null;
  if (offer.files && entry.files) return entry.files;
  if (offer.accounts && entry.accounts) return entry.accounts;
  return entry.answer;
}

/* Plain text of an answer (links reduced to their labels): what search reads. */
export function answerText(answer: Answer): string {
  return answer.flat().join(' ').replace(/\[([^\]]+)\]\([^)]+\)/g, '$1');
}
