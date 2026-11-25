# Kalillac design system

**Technical precision. Premium craftsmanship. Effortless usability.**

This document describes the design system as it is implemented: Phase 4A on the chat workspace and the account
dashboard with My Files, Phase 4B on the homepage, and Phase 4C.1 on the site-wide identity and the Light, Dark and
System appearance (sections 13 and 14). Everything here exists in the code.

The system has **two layers that share one identity**:

| Layer | Where | Character |
| --- | --- | --- |
| **Application workspace** | The chat (`/app/`), the account pages, Privacy and Terms | Restrained, comfortable, consistent; built for long use and focused on the task |
| **Marketing website** | The homepage (`.home-shell`) | Visually compelling, expressive and differentiated; built to show what the product does |

Both layers share the identity colours, the type family, the file-format colours, focus, accessibility and voice.
The marketing layer adds its own display scale, navy-and-blue surfaces, light, depth and section compositions
(section 12). Sections 1–11 are the workspace layer and the shared foundations; where the marketing layer
departs from them, section 12 says so.

Kalillac AI is a product of Aroge Tech LLC.

## 1. Principles (application workspace)

1. **Quiet surfaces, precise edges.** White and near-white surfaces, one-pixel hairlines, restrained shadows.
   Depth says what is above what; it is never decoration.
2. **One blue, used with intent.** Royal blue marks the action to take, a link, and the selected state. It does
   not fill backgrounds or glow.
3. **Type carries the hierarchy.** Size, weight and spacing do the work that boxes and colour would otherwise do.
4. **One filled action per view.** Every other action is outlined or a link.
5. **Nothing invented.** No illustration, mock-up, statistic, testimonial or control stands in for something the
   product does not do.
6. **The same at every size.** A layout is recomposed for a phone, not shrunk.

What the workspace layer avoids: glows and neon, glass effects, large gradients, device mock-ups, floating ornament,
3D graphics, and animation that competes with the customer's work. (The marketing layer uses navy fields, blue light,
perspective and depth on purpose: section 12.)

## 2. Where it lives

| Layer | File | Notes |
| --- | --- | --- |
| Tokens and the public site | `site/src/index.css` | The `--k-*` custom properties on `.site-shell`; every route stylesheet consumes them and none redefines them |
| Account pages, dashboard, dialog | `site/src/account/account.css` | Loaded only with account routes |
| Chat workspace | `frontend/app.css` | The same values under the chat's own names (`--ink`, `--line`, `--blue`); the last section of the file is the design-system layer |

The site (React) and the chat (plain JavaScript) are separate applications. They share values, not a stylesheet.
When a token changes, change it in both places.

## 3. Colour

### Identity

| Token | Value | Use |
| --- | --- | --- |
| `--k-navy` | `#0b1737` | Headings, the one deep surface ("How it works"), the Premium tag |
| `--k-blue` | `#0069ff` | The filled action, the selected state, the eyebrow rule, icons |
| `--k-blue-ink` | `#0057d5` | Blue as text: links and text buttons |
| `--k-blue-deep` / `--k-blue-press` | `#0054d9` / `#0049bd` | Hover and pressed states of the filled action |
| White | `#ffffff` | Surfaces |

### Surfaces and lines

| Token | Value | Use |
| --- | --- | --- |
| `--k-page` | `#f5f7fb` | The page field behind surfaces, quiet bands |
| `--k-ground` | `#f8fafd` | A resting tinted area inside a surface (identity card, empty state, file-row hover) |
| `--k-surface-inset` | `#f3f6fb` | Inset areas: a quoted file name, a segmented control's track |
| `--k-surface-tint` | `#eef4ff` | The selected tab, icon tiles, the Premium note |
| `--k-line-soft` / `--k-line` / `--k-line-strong` | `#e8edf5` / `#dde5f1` / `#c6d2e4` | Section rules / card borders / control borders |

### Text

| Token | Value | Contrast on white | Use |
| --- | --- | --- | --- |
| `--k-ink` | `#0b1737` | 17.6:1 | Headings and primary text |
| `--k-ink-2` | `#2a3a57` | 11.4:1 | Navigation, secondary emphasis |
| `--k-ink-soft` | `#4c5b76` | 6.9:1 | Body copy and descriptions |
| `--k-ink-muted` | `#5d6b84` | 5.4:1 | Captions, metadata, hints |

White on `--k-blue` is 4.7:1. White on the destructive red is 6.6:1. On the tinted page field (`--k-page`),
`--k-ink-muted` is 5.0:1. All text meets WCAG AA (4.5:1); nothing lighter than `--k-ink-muted` is used for text.
Disabled controls and decorative separators are outside that rule.

### States

| State | Text | Border | Background |
| --- | --- | --- | --- |
| Success | `#035f60` | `#c4e6e3` | `#f2fbfa` |
| Warning | `#72542d` | `#e9cfa8` | `#fff6e9` |
| Error and destructive | `#b42318` (`--k-danger`), deep `#912018`, pressed `#7a1b14` | `#f3c9c5` | `#fef3f2` |

A state is never shown by colour alone: each carries a written title, and where it helps, a mark.

File types keep a quiet colour of their own so kinds are easy to tell apart in a list: Word blue, Excel green,
PowerPoint orange, PDF red, images violet, everything else neutral. The colour sits on a 44px badge that also
spells the type ("PDF", "DOCX").

## 4. Typography

**Families.** System fonts only; the site and chat request no font from any other origin.

```
-apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, Helvetica, Arial, sans-serif
ui-monospace, "SF Mono", SFMono-Regular, Menlo, Consolas, "Liberation Mono", monospace
```

**Weights: 400, 500, 600, 700 only.** System fonts do not all carry in-between weights (a request for 800 falls
to a much heavier face on Windows), so nothing else is used.

| Role | Size | Weight | Line height | Tracking |
| --- | --- | --- | --- | --- |
| Display, marketing (homepage h1, `--m-h1`) | `clamp(40px, 3.4vw, 50px)`; `clamp(30px, 9vw, 42px)` on phones | 700 | 1.04 | -0.035em |
| Section heading, marketing (`--m-h2`) | `clamp(28px, 2.5vw, 38px)` | 700 | 1.1 | -0.03em |
| Section heading, workspace (h2) | `clamp(26px, 2.3vw, 32px)` | 700 | 1.15 | -0.025em |
| Page title (account) | `clamp(30px, 2.7vw, 38px)` | 700 | 1.08 | -0.04em |
| Panel and card heading (h3) | 17px | 600 | 1.3 | -0.01em |
| Dialog title | 20px | 700 | 1.25 | -0.015em |
| Lead paragraph | 17px | 400 | 1.6 | 0 |
| Body | 16px | 400 | 1.6 | 0 |
| Small body, descriptions | 14.5px | 400 | 1.55–1.6 | 0 |
| Caption, metadata | 13–13.5px | 400 | 1.5 | 0 |
| Eyebrow and card label | 12px | 700 / 600 | 1 | 0.1em / 0.06em, uppercase |
| Navigation | 14.5px | 500 (600 for the current item) | — | 0 |
| Buttons | 15–15.5px (14px compact) | 600–700 | 1.2 | 0 |
| Chat message | 15.5–16px | 400 | 1.5–1.55 | 0 |

**Measure.** Running text is held to 44–62 characters (`max-width` in `ch`); legal prose to about 75.

**Headings** wrap in balanced lines (`text-wrap: balance`). The homepage headline is three phrases, one to a line
on wide screens: "Research. Write. Code." / "Create Documents." / "All in One Place.", the last in blue.

**Errors and status** are sentences, in 13–14px, weight 600 for an error under a field. An error says what
happened and what to do next.

## 5. Spacing and layout

A 4px base. In practice: 4, 8, 12, 16, 20, 24, 28, 32, 40, 48 and the section scale.

| Token or rule | Value |
| --- | --- |
| Section padding (`--k-section`) | `clamp(48px, 5.2vw, 76px)` top and bottom |
| Site container | `min(1160px, 100% - 80px)`; 56px gutters below 1100px; 40px below 720px |
| Account dashboard frame | `min(1080px, 100% - 80px)` |
| Chat reading column (`--measure`) | 800px |
| Card padding | 20–24px (28px for the homepage composer panel and dialogs) |
| Gap between related items | 8–12px; between groups 20–28px; between sections, the section scale |
| Header height | 72px; 64px on phones |

**Breakpoints:** 1100px (four columns become two), 899px (two-column heroes and the dashboard become one), 720px
(phone layout), 440px and 350px (narrow phones).

**Section introduction (workspace).** An eyebrow and a heading on the left, one supporting sentence on the right;
stacked below 899px. The homepage does not use one repeated introduction: each of its sections has its own
composition (section 12).

**Density.** Related content is grouped under one hairline rather than boxed separately. A page does not leave
a full screen of empty field between two sections, and empty space is never filled with ornament.

## 6. Shape and depth

| Token | Value | Use |
| --- | --- | --- |
| `--k-radius-sm` | 8px | Buttons, inputs, tabs, menu items |
| `--k-radius-md` | 12px | Cards, lists, menus |
| `--k-radius-lg` | 16px | Panels, the account surface, dialogs |
| `--k-shadow-1` | hairline lift | Buttons and cards at rest |
| `--k-shadow-2` | soft card | Raised cards |
| `--k-shadow-3` | panel | The homepage composer, the account surface |
| `--k-shadow-overlay` | long and soft | Menus and dialogs |

A surface has a one-pixel border and at most one shadow. Overlays share one material: a white sheet, 14–16px
corners, the overlay shadow, and a navy scrim at 48% behind a modal dialog.

## 7. Components

### Buttons

| Kind | Class | Appearance | Use |
| --- | --- | --- | --- |
| Primary | `.primary-link`, `.acct-button-primary` | Filled royal blue, white text | The one main action of a view |
| Secondary | `.acct-button-secondary`, `.nav-chat` | White, hairline border, navy text | Every other action |
| Text | `.text-link`, `.acct-text-button`, `.dash-card-link` | Blue text, underlined | Navigation and low-weight actions |
| Destructive entry | `.acct-button-danger` | White, red border, red text | Starts something irreversible (request account deletion) |
| Destructive, quiet | `.acct-button-danger-quiet` | White, neutral border, red text; red tint on hover | A row's Delete |
| Destructive confirm | `.acct-button-destructive` | Filled red, white text | The confirming action inside a dialog, and nowhere else |

**Sizes.** Standalone actions are 48px tall (44px compact), which is also their touch target. Toolbar controls
that sit inside a bar or a composer are smaller by design: 38–40px in the headers and the composers, 36px for
the homepage's Clear draft, 30px for a reasoning-mode segment. Nothing interactive is under 24px except links
inside a line of text.

A pending button stays focusable, is marked `aria-disabled`, shows a spinner and a present-tense label
("Deleting…"), and ignores repeat activation.

The filled action is flat blue. It carries no highlight or gradient: a highlight would take the white label
below 4.5:1.

### Inputs

50px tall, 8px corners, a `--k-line-strong` border, a blue border and a 3px blue ring in focus, a red border
when invalid with the reason on a reserved line beneath (so the form does not move). Labels sit above, in 14px
weight 700. The chat composer is one box containing the field and its controls; the box shows the focus ring.

### Navigation

- **Site header:** the logo, text links with a short blue indicator on hover and on the current page, and
  outlined buttons for the way into the product (Open chat, Create account). On phones, a menu button and a
  panel.
- **Tabs (account dashboard):** a column of tabs beside the panel on wide screens; a row above it below 899px.
  The selected tab has the tinted background (a blue underline in the row form), weight 600 and a blue icon.
  Implemented as the WAI-ARIA tabs pattern: one tab stop, arrow keys on either axis, Home and End. Every panel
  stays mounted, so what a customer typed or loaded survives a change of tab.
- **Segmented control (reasoning modes):** a tinted track with a white, lightly raised selected segment.

### Menus and dropdowns

A white sheet with 8px padding; items are 44px rows with 8–9px corners, an icon tile, a title and one short
line. A menu never covers the header and never exceeds its side of the screen: it scrolls inside itself. The
chat's file menu opens above the composer, or below when there is more room there.

### Dialogs

`.k-dialog` on the site; the chat's dialogs share the same material. A native `<dialog>` opened with
`showModal()`, which supplies the focus trap, Escape and an inert page behind. Width `min(440px, 100vw - 32px)`,
28px padding, a title, a short explanation, and the actions right-aligned (stacked, with the confirming action
first, on phones).

### Destructive actions (the standard)

1. The entry point never acts. It opens a confirmation dialog.
2. The dialog's heading names the consequence: **"Permanently delete this file?"**
3. The object is shown by name, and one sentence says the action can't be undone.
4. Two buttons: **Cancel** (secondary, and where focus starts) and the action by name (**Delete file**, filled
   red).
5. Escape, Cancel and the scrim all close the dialog and change nothing. Focus returns to the control that
   opened it.
6. A failure is reported inside the dialog, which stays open; success closes it and is confirmed by a notice.

File deletion follows this standard now. Other destructive actions adopt it in later phases; until then they
keep their current confirmation steps.

### Notices and status

A notice is a ruled callout: a written title and, if needed, one sentence. Tones: information (blue rule),
success (teal), error (red), and a compact caution for an everyday slip. Inline status text is 13–14.5px in
`--k-ink-muted`. A plan is shown as a tag: outlined for "Free and Premium", filled navy for "Premium".

### File attachments and file lists

- **In a conversation:** a card with a download mark, the file name (one line, ellipsis) and its kind and size.
- **In My Files:** a list in one bordered container. Each row has the type badge, the name (wraps anywhere, never
  overflows), the kind, size and availability, then Download and Delete. On a phone the actions move under the
  text, side by side at full width. An expired file is marked in words and can only be deleted.

### Loading, empty and error states

- **Loading:** a spinner and a sentence ("Loading your files…"), in place, at the size of the content it stands
  for. No skeleton animation.
- **Empty:** a dashed, tinted block with a mark, a short title ("No files yet") and one sentence saying how the
  area fills. It offers an action only if the customer can take it there.
- **Error:** what failed, in a sentence, with "Try again" beside it.

### Focus

Every interactive element shows a 3px `#004dcc` outline, offset 2–4px, on keyboard focus. Composite boxes (the
composer) show the ring on the box and suppress the inner outline. Focus is never removed without a replacement.

## 8. Motion

Three durations (120, 160 and 200ms) and one curve (`cubic-bezier(.2, .7, .2, 1)`). Motion is used for state
changes only: colour and border on hover and focus, a 1px press, a menu or dialog arriving (opacity and a few
pixels of travel). Nothing loops and nothing moves by itself. Under `prefers-reduced-motion: reduce` every
transition and animation is reduced to an instant change.

## 9. Accessibility

The target is WCAG 2.1 AA.

- **Structure:** one `h1` per page; sections are labelled by their headings; lists are lists; tabs, dialogs and
  status regions use their ARIA patterns.
- **Keyboard:** everything is reachable and operable; the order follows the reading order; a dialog traps focus
  and returns it.
- **Contrast:** section 3. **Targets:** 44px for standalone actions; 30–40px for toolbar controls (section 7);
  never under 24px outside running text.
- **Reflow:** no horizontal scrolling from 320px upward or at 200% zoom. Long file names and addresses wrap.
- **Language:** errors say what happened and what to do; a control's name says what it does.

## 10. Voice

Confident, direct, natural and short. State what the product does; do not hedge and do not exaggerate.

| Instead of | Write |
| --- | --- |
| "Uploading and creating files needs a Kalillac Premium account." | "Create documents and upload files with a Kalillac Premium account." |
| "Uploading and creating files is part of Kalillac Premium." | "Create documents and upload files with Kalillac Premium." |
| "You don't have any Spaces yet. Name your first one below to get started." | "Create your first Space: give it a name below." |
| "Delete it permanently?" | "Permanently delete this file?" |
| "No files are stored in your account." | "No files yet" |

Rules:
- Name plans as **Free** and **Kalillac Premium**. Say what each includes; never state a price or a limit the
  page was not given by the server.
- Never remove or soften a privacy, security or billing disclosure to make copy shorter.
- Do not describe a capability a deployment does not offer. Sections about accounts, Premium and files appear only
  where the deployment marks them as offered.

## 11. Extending the system

1. Use the tokens. A new colour, radius or shadow is a change to this document first.
2. Reuse a component before adding one. If a page needs a variant, add it to the component's family here.
3. Keep `data-testid` hooks stable: tests and tools find elements by them.
4. Check every change at 1440 × 900, 768 × 1024 and 390 × 844, with the keyboard, and with reduced motion.
5. A homepage change is checked against the owner-approved reference as well (section 12), in real browser
   screenshots, not only by the tests.

## 12. The marketing layer (homepage)

The homepage is one customer argument, and each section has one job and its own composition:

| Section | Job | Composition |
| --- | --- | --- |
| Header | Way in and way around | Navy bar, the reversed logo, Features / Privacy / How it works / Premium, outlined Open chat, Sign in, filled Create account |
| Hero | What Kalillac is, and a way to start | Navy field with blue light and fine flowing lines; the three-phrase headline, one primary action (Start a private session), an outlined Create an account, three trust statements; genuine document pages fanned in perspective on the right |
| Composer | Start now | The real message box, raised over the hero's lower edge: the box on the left, the four examples on the right |
| Premium | What Premium makes | Navy panel: what Premium adds and one filled action above; the four genuine sample documents on a white sheet below, each with a preview and a download; then the three ways to use Kalillac |
| How it works | Three steps | A short introduction beside three step cards joined by arrows |
| Privacy | What is kept, where, for how long | One navy panel: the promise and the Privacy Policy link on the left; temporary chat, Spaces, files and providers on the right |
| Closing | Act | A bright blue band: Open chat (light) and Create an account (outlined) |

**Tokens** (on `.home-shell`, so nothing else changes): `--m-navy-0…3` (#040a1f, #071233, #0b1c4a, #10286b),
`--m-blue`, `--m-blue-2`, `--m-blue-3` (#0069ff, #2f80ff, #5aa2ff), text on navy `--m-on-dark` / `-2` / `-3`
(#f4f7ff, #c9d5ee, #a9b8d8; at least 7:1 on the navy fields), `--m-h1`, `--m-h2`, `--m-section`
(`clamp(56px, 6.2vw, 96px)`), `--m-overlap` (72px, 44px on phones), `--m-radius` (22px), `--m-panel-shadow`.
The marketing container is `min(1200px, 100% - 80px)`, 16px gutters on phones.

**Light and depth.** Radial blue light inside navy fields, one blurred highlight under the hero's documents, and a
few thin SVG curves; panels have 20–26px corners and one long, soft shadow. Text never sits on a gradient it has
not been measured against; the filled blue button stays flat (4.7:1).

**Product evidence, never invention.** The documents in the hero and the Premium showcase are genuine outputs of
Kalillac's document engines (`site/public/samples/`, generated with their previews and `site/src/home/sample-manifest.ts`
by the Phase 4B review folder's `make_samples.py`). They are labelled as sample outputs from prepared
specifications with fictional businesses; every preview is a rendering of exactly the file offered for download.
No illustration, statistic, price or testimonial stands in for something the product does not do.

**Format colours** are the account's My Files family, filled: Word #1b4fbf, Excel #17693d, PowerPoint #a8470f,
PDF #a8261c (white text, at least 4.5:1).

**Filled actions.** The hero has one (Start a private session). The reference's header (Create account) and the
Premium panel (See what Premium includes) each have their own; nothing else is filled.

**Deployments.** With accounts and files, the hero shows the documents and the headline says "Create Documents".
Without files there is nothing to make, so the hero is the statement alone (centred) and its second line is
"Code. Learn."; without accounts there is no Premium section, no Premium link and no account entry.

**Motion.** None continuous: the homepage's light and lines are still. Hover lifts are 2px at most; under reduced
motion every transition is instant.

**Tablets.** Between 721px and 1120px, on an accounts deployment, the header keeps the logo, Open chat, Sign in,
Create account and the menu; the section links move into the menu.

## 13. Three environments, one identity (Phase 4C.1)

Every page opens under the same navy bar with the reversed logo, so the product is recognisable from the first
homepage visit to the daily workspace. Below the bar, three environments share the palette, type, icons, focus and
voice, and differ in how much they show:

| Environment | Pages | Character | What carries the brand |
| --- | --- | --- | --- |
| **Marketing** | Homepage | Expressive, persuasive (section 12) | Navy fields, blue light, real documents |
| **Authentication and subscription** | Sign in, create account, recovery, verification, Premium | Welcoming and composed; one task, one way forward | A navy band under the header; the task on a raised surface that rises over it; beside a form, a navy panel with the page's one note and the large circle of Kalillac's document covers. Premium has a navy hero, the membership card, feature cards, real sample documents and the comparison |
| **Application workspaces** | Chat, Spaces, account dashboard, Privacy, Terms | Calm, organised, built for long reading and work | The navy bar; the dashboard's title on the navy band and its work on one raised surface; the Premium membership card; blue for the selected and the actionable; the legal pages' navy title band |

Rules:

- **The navy band** (`.acct::before`, `.doc-head::before`, `.premium-hero`) is the homepage hero's gradient
  (`#040a20 → #071538 → #0a2263` with radial blue light) and one or two fine rings. It never sits behind running
  text other than a page's title block.
- **Surfaces rise over the band**: 18–24px corners, a hairline, and one long soft shadow. A page has one such
  surface; cards inside it are flat with hairlines.
- **Gold is for membership only**: the Premium mark and the Premium badge (`#ffd66b → #f3a922`, dark brown text).
- **Decoration stays out of the work**: no gradients behind messages, forms, tables or lists.
- **The header** is `.site-header-dark` on every site page and `.app-header` in the chat (`#050d2a`), in both
  appearances. Focus rings on it are white.
- **Nothing is invented**: the Premium page states only what the server's plan facts give it; without a price
  from the server it explains where the price is shown.

## 14. Appearance: Light, Dark and System (Phase 4C.1)

**The choice.** Light, Dark or System; System is the default and follows the device. It is made in the account
dashboard (Overview → Appearance), in the footer of every site page except the homepage, and in the chat (footer →
Appearance). Each control is one radio group: arrow keys move the choice, only the chosen option is in the tab
order, and the change applies at once.

**Where it lives.** One `localStorage` key, `kalillac.appearance`, holding exactly `light` or `dark`. System is the
absence of the key, so a browser that never chose stores nothing. It contains no identity, account or conversation
data and is never sent anywhere; there is no server-side preference yet. Only three files touch it:
`frontend/appearance.js`, `site/public/appearance-init.js` and `site/src/appearance.ts`. The tests name those files
by their full path, pin every statement in them that touches storage (the key, the three operations, the narrowed
value) and reject the word `localStorage` anywhere else; a set of deliberate violations proves the tests catch them.
Changing how the choice is stored means changing those pinned statements in `test_homepage_handoff.py` on purpose.

**How it is applied.** A small same-origin script in `<head>` sets `data-theme="light|dark"` (what is shown) and
`data-appearance` (the choice) on `<html>` before anything is drawn, so a page never flashes the wrong appearance;
no inline script or style is used. Stylesheets key on `:root[data-theme="dark"]`.

**The homepage is fixed.** Its marketing composition does not change with the appearance (`.home-shell` is
excluded from the dark tokens) and it offers no control.

**The dark palette is designed, not inverted.** No `filter`, no blanket inversion.

| Role | Light | Dark |
| --- | --- | --- |
| Page field | `#f5f7fb` | `#070d1f` |
| Ground / inset | `#f8fafd` / `#f3f6fb` | `#0b1429` / `#0c1630` |
| Surface / raised | `#ffffff` | `#101b36` / `#111d3a` |
| Tinted (selected) | `#eef4ff` | `#152a57` |
| Lines (soft, normal, strong) | `#e8edf5`, `#dde5f1`, `#c6d2e4` | `#1a2848`, `#24345a`, `#34487a` |
| Ink (primary, secondary, soft, muted) | `#0b1737`, `#2a3a57`, `#4c5b76`, `#5d6b84` | `#eef3ff`, `#d3dcf0`, `#b4c1dc`, `#96a6c6` |
| Link and accent text | `#0057d5` | `#8cc0ff` |
| Filled action | `#0069ff`, white label | `#0069ff`, white label (unchanged: 4.7:1) |
| Focus ring | `#004dcc` | `#8cc0ff` (white on the navy bar) |
| Success / warning / error text | `#035f60` / `#72542d` / `#b42318` | `#5fd6c4` / `#f1c77a` / `#ff9d92` on their dark tints |

- **Text blue and fill blue are different in dark.** Links, icons and selected lines use the light blue; filled
  controls keep the solid `#0069ff` under white.
- **File formats keep their hue** on dark tiles (Word blue, Excel green, PowerPoint orange, PDF red, image violet).
- **Code** has its own dark syntax colours on the inset surface; documents and their previews are never recoloured.
- **Dialogs and menus** use the raised surface with a darker scrim (`rgba(2, 5, 16, .7)`).
- **The chat** carries the same values under its own token names (`--paper`, `--panel`, `--ink`, `--line`, `--blue`).
- **Placeholders** have an explicit colour at full opacity in each appearance (never the browser's default grey):
  light `#5d6b84` on white, dark `#96a6c6` on the field. They are measured from the `::placeholder` pseudo-element.
- **A control shown as an image names itself.** Where a link shows one of two logos depending on the appearance, the
  link carries the name (`aria-label`) and both images are decorative; a hidden image's `alt` names nothing.
- **Controls are pressed, not read.** Arrows, thumbnails and page images in the document preview are unselectable and
  not draggable; ordinary text, including the preview's title and notes, stays selectable.

**Checking a change.** Review every changed page in both appearances at 1440 × 900, 768 × 1024 and 390 × 844, with
the keyboard. Measure text contrast against the surface actually behind it; a ring or text over a gradient is
measured from pixels, not assumed. Placeholders are pseudo-elements and names are computed by the browser: measure
both from the browser, not from the markup.

## 15. Personalization: the display name (Phase 4C.2)

A signed-in customer is greeted by their display name: **"Hey there, FoxTrout!"** Only in two places, the account
overview's identity card and the line above the empty chat workspace's question; never in the header, never in
every response, and never for a visitor who is not signed in. While the account is loading, or when no name can be
had, the greeting is neutral ("Hey there!" on the account page; nothing at all in the chat).

- **Text, isolated.** A name is always rendered as text inside `<bdi>`, so a right-to-left name cannot reorder the
  punctuation around it. Never `innerHTML`, never markup.
- **Fresh, never remembered.** A browser can be shared, so a name is shown only from an answer the page is still
  waiting for: it goes the moment the tab is hidden, the page is left or Sign out is pressed, and comes back only
  from a new, well-formed signed-in answer (anything else leaves the greeting neutral). In the profile dialog a
  suggestion belongs to its own request, opening and field: a late one never overwrites what the customer typed.
- **Long names wrap.** Up to 32 characters, including unbroken ones (`overflow-wrap: anywhere`, a `min-width: 0`
  parent): the card, the header and the page never scroll sideways, from 320 px up.
- **Update your profile** is a compact secondary button on the identity card (on the Premium membership card, the
  outlined white variant used on navy). It opens the standard dialog: the current name selected, "Suggest another
  name" (fills the field, saves nothing), then Cancel and Save. Focus returns to the button, or to the success notice
  after a save. Field errors sit under the field and the field takes focus; a failed request is the dialog's alert.
- **Colour.** The account greeting uses the ink token (white on the membership card); the chat greeting uses the
  text blue (`#0057d5`, `#8cc0ff` in Dark). Both measured at 4.5:1 or more in Light and Dark.
- **Never stored in the browser**, never sent to a provider (candidate/ACCOUNT_PROFILES.md).
