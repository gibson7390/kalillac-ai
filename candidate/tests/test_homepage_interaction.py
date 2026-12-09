"""Homepage composer and the /app/ workspace: interaction, layout and structure.

The homepage hero holds one real message box (site/src/App.tsx): clicking,
typing, editing, clearing, the "Start a private session" CTA and the four
examples all stay on "/" and send nothing; only Send hands the draft to /app/
(test_homepage_handoff.py). These tests drive that composer with trusted mouse,
touch and keyboard input, the page structure below the hero at every required
viewport and at the browser's own 200% zoom, the /app/ header, empty state and
composer, and End & erase in /app/.

Browser tests drive the BUILT site (site/dist/public) with the canonical
frontend/ chat at /app/, served from loopback only by the harness in
test_homepage_handoff.py. Headless Edge (or another Chromium-family browser) is
controlled over the DevTools protocol: exact 1440 x 900 desktop and 390 x 844
touch-phone viewports, emulated prefers-reduced-motion, and real (trusted)
input. Nothing leaves the machine.

Without a browser or a site build the browser tests skip (on Windows a
missing Edge fails, as in the other frontend tests). The static checks
always run.
"""
from __future__ import annotations

import json
import re
import shutil
import subprocess
import time

import pytest

from test_homepage_handoff import (
    APP_TSX,
    APP_JS,
    INDEX_HTML,
    REPO,
    SITE,
    SITE_CSS,
    VIEWPORTS,
    Site,
    browser_page,
    require_browser_and_build,
)


# The commit this slice's dependency guard compares against. /app/ may differ
# only in its own files; the site's build and dependency files only by the
# reviewed edits below.
SLICE_BASE = "92a4984792ac0bfb4c1952555e08300d094ab3a0"
GAP_BELOW_HEADER = 16


class Page:
    def __init__(self, devtools, session):
        self.dt, self.session = devtools, session

    def eval(self, body: str):
        result = self.dt.call("Runtime.evaluate", {
            "expression": f"(async () => {{ {body} }})()",
            "awaitPromise": True, "returnByValue": True}, self.session)
        assert "exceptionDetails" not in result, result["exceptionDetails"]
        return result["result"].get("value")

    def click(self, x: float, y: float):
        """A real (trusted) left click at top-level viewport coordinates."""
        for kind in ("mouseMoved", "mousePressed", "mouseReleased"):
            self.dt.call("Input.dispatchMouseEvent", {
                "type": kind, "x": x, "y": y, "button": "left" if kind != "mouseMoved" else "none",
                "buttons": 1 if kind == "mousePressed" else 0, "clickCount": 1}, self.session)


# The /app/ chat composer, on its own top-level page. All coordinates are top-level.
COMPOSER_HELPERS = r"""
window.__cx = {
  wait: ms => new Promise(r => setTimeout(r, ms)),
  doc: () => document,
  win: () => window,
  off: () => ({left: 0, top: 0}),
  el: id => window.__cx.doc().getElementById(id),
  abs: el => { const o = window.__cx.off(), b = el.getBoundingClientRect();
    return {left: o.left + b.left, top: o.top + b.top, right: o.left + b.right, bottom: o.top + b.bottom,
            width: b.width, height: b.height}; },
  setValue: v => { const i = window.__cx.el('composer-input'); i.value = v;
    i.dispatchEvent(new (window.__cx.win().Event)('input', {bubbles: true})); },
  blurAll: () => { const d = window.__cx.doc(); if (d.activeElement) d.activeElement.blur();
    if (document.activeElement && document.activeElement !== document.body) document.activeElement.blur(); },
  probe: (x, y) => { const o = window.__cx.off(), d = window.__cx.doc();
    const el = d.elementFromPoint(x - o.left, y - o.top);
    return { id: el ? (el.id || el.tagName.toLowerCase()) : null,
             cursor: el ? window.__cx.win().getComputedStyle(el).cursor : null }; },
  state: () => { const i = window.__cx.el('composer-input');
    const child = window.__cx.win().__HANDOFF_CHILD__ || {requests: []};
    return { focused: window.__cx.doc().activeElement === i,
             value: i.value, selectionStart: i.selectionStart, selectionEnd: i.selectionEnd,
             requests: child.requests.map(r => r.body) }; },
};
return true;
"""


def run_composer_scenario(page: Page) -> dict:
    """Pointer, caret and focus behavior of the complete composer surface,
    then one real Send click (scripted /api/chat; nothing leaves the page)."""
    r: dict = {}
    page.eval(COMPOSER_HELPERS)
    page.eval("""for (let i = 0; i < 400 && !(window.__cx.doc() && window.__cx.el('composer-input')); i++)
        await window.__cx.wait(25);
      await window.__cx.wait(300); window.__cx.setValue(''); return true;""")

    r["geometry"] = page.eval("""const c = window.__cx, cs = el => c.win().getComputedStyle(el);
      return { shell: c.abs(c.el('composer-shell')), input: c.abs(c.el('composer-input')),
               send: c.abs(c.el('send-btn')), erase: c.abs(c.el('erase-btn')),
               shellCursor: cs(c.el('composer-shell')).cursor, inputCursor: cs(c.el('composer-input')).cursor,
               caretColor: cs(c.el('composer-input')).caretColor, inputColor: cs(c.el('composer-input')).color,
               shellBackground: cs(c.el('composer-shell')).backgroundColor,
               innerWidth, docScrollWidth: document.documentElement.scrollWidth };""")
    shell, field, send = (r["geometry"][k] for k in ("shell", "input", "send"))
    mid_x, mid_y = field["left"] + field["width"] / 2, field["top"] + field["height"] / 2

    # A restrained hover cue: the box's border changes while the pointer is
    # over its padding (and never the cursor of Send).
    border = "return window.__cx.win().getComputedStyle(window.__cx.el('composer-shell')).borderTopColor;"
    page.eval("window.__cx.blurAll(); return true;")
    page.dt.call("Input.dispatchMouseEvent", {"type": "mouseMoved", "x": 1, "y": 1}, page.session)
    r["borderIdle"] = page.eval(border)
    page.dt.call("Input.dispatchMouseEvent", {"type": "mouseMoved", "x": shell["left"] + 6, "y": mid_y}, page.session)
    time.sleep(0.25)
    r["borderHover"] = page.eval(border)
    page.dt.call("Input.dispatchMouseEvent", {"type": "mouseMoved", "x": 1, "y": 1}, page.session)
    # The padding gap before Send: beside the field, or, in a phone-width
    # frame where the field has the first row to itself, between End & erase
    # and Send on the second.
    erase = r["geometry"]["erase"]
    before_send = field["right"] if send["top"] < field["bottom"] else erase["right"]
    points = {
        "above": (mid_x, shell["top"] + 4),
        "below": (mid_x, shell["bottom"] - 4),
        "left": (shell["left"] + 6, mid_y),
        "between-field-and-send": ((before_send + send["left"]) / 2, send["top"] + send["height"] / 2),
    }

    # ---- padding presses focus the field and change nothing ---------------------------------
    r["padding"] = {}
    for name, (x, y) in points.items():
        before = page.eval(f"window.__cx.blurAll(); await window.__cx.wait(30); "
                           f"return {{ probe: window.__cx.probe({x}, {y}), state: window.__cx.state() }};")
        page.click(x, y)
        time.sleep(0.15)
        r["padding"][name] = {"before": before, "after": page.eval("return window.__cx.state();")}

    # With a draft: a padding press focuses without touching the text.
    page.eval("window.__cx.setValue('draft text'); window.__cx.blurAll(); return true;")
    page.click(*points["above"])
    time.sleep(0.15)
    r["paddingWithDraft"] = page.eval("return window.__cx.state();")

    # ---- the field itself keeps native caret placement --------------------------------------
    page.eval("window.__cx.setValue('hello world'); window.__cx.blurAll(); return true;")
    page.click(field["left"] + 13, mid_y)
    time.sleep(0.15)
    r["fieldClickStart"] = page.eval("return window.__cx.state();")
    page.click(field["right"] - 8, mid_y)
    time.sleep(0.15)
    r["fieldClickEnd"] = page.eval("return window.__cx.state();")

    # ---- Send is never intercepted --------------------------------------------------------------
    r["sendEnabled"] = page.eval("""window.__cx.setValue('Send test');
      const b = window.__cx.el('send-btn');
      return { disabled: b.disabled, cursor: window.__cx.win().getComputedStyle(b).cursor,
               state: window.__cx.state() };""")
    page.click(send["left"] + send["width"] / 2, send["top"] + send["height"] / 2)
    time.sleep(0.8)
    r["afterSend"] = page.eval("""return { ...window.__cx.state(),
      users: [...window.__cx.doc().querySelectorAll('#thread .msg-user .bubble')].map(b => b.textContent),
      innerWidth, docScrollWidth: document.documentElement.scrollWidth };""")
    return r


@pytest.fixture(scope="module", params=["desktop", "mobile"])
def direct_app(request, tmp_path_factory):
    """The composer scenario on a direct, top-level visit to /app/."""
    browser = require_browser_and_build()
    viewport = request.param
    profile = tmp_path_factory.mktemp(f"edge-direct-app-{viewport}")
    site = Site()
    site.child_passive = True

    with site.http:
        with browser_page(browser, profile, VIEWPORTS[viewport], viewport == "mobile") as (devtools, session):
            page = Page(devtools, session)
            devtools.call("Page.navigate", {"url": site.http.origin + "/app/"}, session)
            time.sleep(0.5)
            chrome = page.eval(APP_CHROME)
            result = run_composer_scenario(page)
            result["chrome"] = chrome
            result["path"] = page.eval("return location.pathname + location.search + location.hash;")

    shutil.rmtree(profile, ignore_errors=True)
    result["viewport"], result["size"] = viewport, VIEWPORTS[viewport]
    return result


EXAMPLE_PROMPTS = ('Find this week’s biggest technology stories', 'Draft a professional email', 'Build a simple Python password generator', 'Explain how encryption works')
TASK_LABELS = ('Research the current web', 'Write and revise', 'Code and debug', 'Learn anything')
MEMORY_SENTENCE = "Temporary session data can remain in server memory until capacity limits or a restart clear it."
# Claims the homepage must never make.
FORBIDDEN_CLAIMS = ("end-to-end", "end to end", "deleted immediately", "immediately deleted",
                    "immediate deletion", "zero retention", "zero-retention", "completely private",
                    "never stored", "nothing is stored")



# A claim preceded directly by one of these words is negated, not made.
NEGATIONS = ("not", "no")


def makes_claim(text: str, claim: str) -> bool:
    """True when `text` makes `claim` affirmatively at least once.

    Each occurrence of the claim is checked on its own: it is negated only
    when the word immediately before it is "not" or "no" (for example "That
    is not immediate deletion"). Any other occurrence is an affirmative claim.
    """
    text, claim = text.lower(), claim.lower()
    start = text.find(claim)
    while start != -1:
        words_before = text[:start].split()
        if not words_before or words_before[-1] not in NEGATIONS:
            return True
        start = text.find(claim, start + 1)
    return False


@pytest.mark.parametrize("text, expected", [
    ("immediate deletion", True),
    ("We offer immediate deletion of your data.", True),
    ("not immediate deletion", False),
    ("no immediate deletion", False),
    ("That is not immediate deletion from the server.", False),
    ("There is No immediate deletion.", False),
    # One negated and one affirmative occurrence: still a claim.
    ("This is not immediate deletion, but we promise immediate deletion later.", True),
    ("Nothing here mentions it.", False),
])
def test_makes_claim_distinguishes_claims_from_negations(text, expected):
    assert makes_claim(text, "immediate deletion") is expected


# --- landing layout -------------------------------------------------------------------------------


def luminance(rgb: str) -> float:
    r, g, b = (int(v) / 255 for v in re.findall(r"\d+", rgb)[:3])
    lin = [c / 12.92 if c <= 0.03928 else ((c + 0.055) / 1.055) ** 2.4 for c in (r, g, b)]
    return 0.2126 * lin[0] + 0.7152 * lin[1] + 0.0722 * lin[2]


STRUCTURE = r"""
for (let i = 0; i < 400 && !document.getElementById('home-composer-input'); i++) {
  await new Promise(r => setTimeout(r, 25));
}
await new Promise(r => setTimeout(r, 400));
const q = s => document.querySelector(s), qa = s => [...document.querySelectorAll(s)];
const rect = el => { const b = el.getBoundingClientRect();
  return {left: b.left, top: b.top + scrollY, right: b.right, bottom: b.bottom + scrollY, width: b.width,
          height: b.height}; };
const visible = el => { const s = getComputedStyle(el), b = el.getBoundingClientRect();
  return s.display !== 'none' && s.visibility !== 'hidden' && b.width > 0 && b.height > 0; };
const words = el => el ? el.textContent.replace(/\s+/g, ' ').trim() : null;
const panel = q('[data-testid="home-composer"]').getBoundingClientRect(), shell = q('.hc-shell').getBoundingClientRect();
const send = q('[data-testid="button-home-send"]').getBoundingClientRect();
const alpha = c => { const m = c.match(/rgba?\(([^)]+)\)/); if (!m) return 0; const p = m[1].split(',');
  return p.length > 3 ? parseFloat(p[3]) : 1; };
const ORDER = ['section-hero', 'section-entry', 'section-premium', 'section-how', 'section-trust', 'section-closing'];
const present = ORDER.map(id => q(`[data-testid="${id}"]`)).filter(Boolean);
// Wait for the hero's document pages (eager images) to finish loading.
for (let i = 0; i < 200 && qa('[data-testid="hero-documents"] img').some(img => !img.complete); i++) {
  await new Promise(r => setTimeout(r, 25));
}
return {
  innerWidth, innerHeight, dpr: devicePixelRatio,
  docScrollWidth: document.documentElement.scrollWidth, bodyScrollWidth: document.body.scrollWidth,
  pageHeight: document.documentElement.scrollHeight,
  showcase: q('.home-shell').getAttribute('data-showcase'),
  h1s: qa('h1').map(h => words(h)),
  heroEyebrow: (() => { const e = q('.hero .eyebrow'); return [e.tagName, e.textContent]; })(),
  // Filled calls to action (a solid, non-white background) outside the composer, where each one sits.
  // The bypass control (Phase 4C.3 refinement, AX-08) is shown only while it has keyboard focus: not a call to action.
  filled: qa('a, button').filter(visible).filter(e => !e.closest('.home-composer') && !e.classList.contains('skip-link'))
    .filter(e => alpha(getComputedStyle(e).backgroundColor) > 0.5
      && getComputedStyle(e).backgroundColor !== 'rgb(255, 255, 255)')
    .map(e => [words(e), (e.closest('section, header') || {}).getAttribute ? (e.closest('section') ?
      e.closest('section').getAttribute('data-testid') : 'header') : null]),
  navLinks: qa('.site-nav a').filter(visible).map(a => [a.textContent.trim(), a.getAttribute('href')]),
  menuToggle: visible(q('[data-testid="button-mobile-menu"]')),
  shellTopInViewport: Math.round(shell.top), shellBottomInViewport: Math.round(shell.bottom),
  sendBottomInViewport: Math.round(send.bottom), panelBottomInViewport: Math.round(panel.bottom),
  headerBottom: Math.round(q('.site-header').getBoundingClientRect().bottom), iframes: qa('iframe').length,
  sections: present.map(el => el.getAttribute('data-testid')),
  sectionsInOrder: present.every((el, i) => i === 0 ||
    (present[i - 1].compareDocumentPosition(el) & Node.DOCUMENT_POSITION_FOLLOWING)),
  footerLast: !!(present[present.length - 1].compareDocumentPosition(q('.site-footer')) & Node.DOCUMENT_POSITION_FOLLOWING),
  sectionTops: present.map(el => Math.round(rect(el).top)),
  removed: ['section-tools', 'section-promise', 'section-flow', 'section-demos', 'section-explain', 'section-mobile-app',
            'home-account-features', 'flow-summary', 'memory-explain'].filter(id => q(`[data-testid="${id}"]`)),
  heroDocs: qa('[data-testid="hero-documents"] img').map(img => ({ loaded: img.complete && img.naturalWidth > 0,
    width: img.getAttribute('width'), height: img.getAttribute('height'), loading: img.loading })),
  heroDocsLabel: (q('[data-testid="hero-documents"]') || {getAttribute: () => null}).getAttribute('aria-label'),
  heroDocsInHero: (() => { const d = q('[data-testid="hero-documents"]'); if (!d) return null;
    const a = d.getBoundingClientRect(), h = q('[data-testid="section-hero"]').getBoundingClientRect();
    return a.top >= h.top - 1 && a.bottom <= h.bottom + 1 && a.left >= -1 && a.right <= innerWidth + 1; })(),
  samples: qa('[data-testid="sample-gallery"] li').map(li => ({
    testid: li.getAttribute('data-testid'), title: words(li.querySelector('h4')),
    preview: li.querySelector('button').getAttribute('aria-label'),
    download: [li.querySelector('a[download]').getAttribute('href'), li.querySelector('a[download]').hasAttribute('download'),
               li.querySelector('a[download]').getAttribute('aria-label')],
    image: (img => [img.getAttribute('width'), img.getAttribute('height'), img.loading])(li.querySelector('img')) })),
  galleryLine: words(q('.m-gallery-line')), provenance: words(q('[data-testid="sample-provenance"]')),
  premiumLink: (q('[data-testid="link-home-premium"]') || {getAttribute: () => null}).getAttribute('href'),
  plans: qa('[data-testid="plan-comparison"] li[data-testid^="plan-"]').map(li => [li.getAttribute('data-testid'), words(li)]),
  steps: qa('[data-testid="how-flow"] .m-flow-step').map(li => words(li.querySelector('h3'))),
  howBadges: qa('[data-testid="how-flow"] .m-flow-link').map(b => [words(b), b.getAttribute('data-secure')]),
  howNote: words(q('[data-testid="how-flow"] .m-flow-note')),
  howPrivacy: (q('[data-testid="link-how-privacy"]') || {getAttribute: () => null}).getAttribute('href'),
  howText: words(q('[data-testid="section-how"]')),
  howOverflow: (s => s ? s.scrollWidth - s.clientWidth : null)(q('[data-testid="section-how"]')),
  // The desktop connectors, in page coordinates: where the answer path to the customer starts and ends, and the
  // cards it must connect (Kalillac and Your Response; never OpenAI).
  howWires: (() => { const svg = q('[data-testid="how-flow"] .m-flow-wires'); if (!svg) return null;
    const at = (path, t) => { const p = path.getPointAtLength(t * path.getTotalLength()), m = path.getScreenCTM();
      return [p.x * m.a + m.e, p.y * m.d + m.f]; };
    const box = name => { const r = rect(q(`[data-flow-card="${name}"]`)); return [r.left, r.top, r.right, r.bottom]; };
    const deliver = svg.querySelector('.m-wire-deliver');
    return { paths: qa('[data-testid="how-flow"] .m-flow-base path').map(p => p.getAttribute('class')),
      deliver: deliver ? [at(deliver, 0), at(deliver, 1)] : null,
      kalillac: box('kalillac'), openai: box('openai'), response: box('response') }; })(),
  trust: qa('[data-testid="section-trust"] li').map(li => [li.getAttribute('data-testid'), words(li.querySelector('h3')),
    words(li.querySelector('p'))]),
  privacySections: qa('section').filter(s => s.textContent.includes('Temporary session data can remain in server memory')).length,
  privacyLink: (q('[data-testid="link-full-privacy"]') || {getAttribute: () => null}).getAttribute('href'),
  closing: qa('[data-testid="section-closing"] a').map(a => [words(a), a.getAttribute('href')]),
  footer: words(q('[data-testid="footer-copyright"]')), company: words(q('[data-testid="footer-company"]')),
  footerLinks: qa('.footer-links a').map(a => [words(a), a.getAttribute('href')]),
  imagesWithoutSize: qa('main img').filter(img => !img.getAttribute('width') || !img.getAttribute('height')).length,
  pageText: document.body.innerText.replace(/\s+/g, ' '),
  animations: document.getAnimations().filter(a => a.playState === 'running').length,
  path: location.pathname, href: location.href,
};
"""

# name: (size, phone, reduced motion, real browser zoom percent or None, deployment marks).
# The launch configuration (accounts and files) is the owner-approved composition, at every required viewport; a
# deployment without them (no account, no files, so no Premium and no documents) is checked at three.
LAUNCH = ("accounts", "files")
STRUCTURE_VIEWPORTS = {
    "1920x1080": ((1920, 1080), False, False, None, LAUNCH),
    "1440x900": ((1440, 900), False, False, None, LAUNCH),
    "1440x900-reduced-motion": ((1440, 900), False, True, None, LAUNCH),
    "1024x768": ((1024, 768), False, False, None, LAUNCH),
    "1024x1366": ((1024, 1366), False, False, None, LAUNCH),
    "768x1024": ((768, 1024), True, False, None, LAUNCH),
    "320x844": ((320, 844), True, False, None, LAUNCH),
    "390x844": ((390, 844), True, False, None, LAUNCH),
    "360x800": ((360, 800), True, False, None, LAUNCH),
    # A 1440 x 900 browser window at the browser's own 200% page zoom (no emulation).
    "1440x900-window-zoom200": ((1440, 900), False, False, 200, LAUNCH),
    "1440x900-without-accounts": ((1440, 900), False, False, None, ()),
    # Phase 4B corrections: accounts without files (Codex: file wording keyed on accounts) -- no file is promised.
    "1440x900-accounts-without-files": ((1440, 900), False, False, None, ("accounts",)),
    "390x844-accounts-without-files": ((390, 844), True, False, None, ("accounts",)),
    "390x844-without-accounts": ((390, 844), True, False, None, ()),
    "320x844-without-accounts": ((320, 844), True, False, None, ()),
}


@pytest.fixture(scope="module", params=list(STRUCTURE_VIEWPORTS))
def structure(request, tmp_path_factory):
    browser = require_browser_and_build()
    size, mobile, reduced, zoom, marks = STRUCTURE_VIEWPORTS[request.param]
    profile = tmp_path_factory.mktemp(f"edge-structure-{request.param}")
    site = Site()
    site.marks = marks

    with site.http:
        with browser_page(browser, profile, size, mobile, reduced_motion=reduced,
                          zoom_percent=zoom) as (devtools, session):
            page = Page(devtools, session)
            devtools.call("Page.navigate", {"url": site.http.origin + "/"}, session)
            time.sleep(0.5)
            result = page.eval(STRUCTURE)
            result["requests"] = [path for path in site.http.paths
                                  if path.startswith("/app/") or path.startswith("/api/") or "POST" in path]

    shutil.rmtree(profile, ignore_errors=True)
    result.update(name=request.param, size=size, mobile=mobile, reduced=reduced, zoom=zoom, launch=marks == LAUNCH,
                  accounts="accounts" in marks, files="files" in marks)
    return result


def test_structure_has_one_h1_and_one_primary_action_in_the_hero(structure):
    launch, accounts, files = structure["launch"], structure["accounts"], structure["files"]
    assert structure["showcase"] == ("documents" if files else "statement")
    assert structure["h1s"] == ["Research. Write. Code. Create Documents. All in One Place." if files
                                else "Research. Write. Code. Learn. All in One Place."]
    assert structure["heroEyebrow"] == ["SPAN", "A private AI assistant"]
    filled = [[label.replace(" ", " "), where] for label, where in structure["filled"]]
    # The hero has exactly one filled action. Beyond it, only the owner-approved references' own filled actions:
    # Create account in the navy header, See what Premium includes in the Premium showcase, the free and Premium cards'
    # actions (reference 1, 2026-12-03) and Read the Privacy Policy in the privacy panel (reference 3) -- launch only.
    assert [label for label, where in filled if where == "section-hero"] == ["Start a private session"], filled
    allowed = {("Start a private session", "section-hero"), ("Create account", "header"),
               ("See what Premium includes", "section-premium"), ("Create free account", "section-premium"),
               ("Explore Premium", "section-premium"), ("Read the Privacy Policy", "section-trust")}
    assert all(tuple(item) in allowed for item in filled), filled
    if not accounts:
        assert filled == [["Start a private session", "section-hero"], ["Read the Privacy Policy", "section-trust"]], filled
    width = structure["innerWidth"]
    if not structure["mobile"] and width >= 1121 and accounts:
        assert structure["navLinks"] == [["Features", "/#product"], ["Privacy", "/privacy"],
                                         ["How it works", "/#how-it-works"], ["Premium", "/#premium"],
                                         ["Open chat", "/app/"], ["Sign in", "/account/sign-in"],
                                         ["Create account", "/account/create"]]
        assert not structure["menuToggle"]
    elif 721 <= width <= 1120 and accounts:
        # Tablets: the section links move into the menu, so the header never wraps or crowds.
        assert structure["navLinks"] == [["Open chat", "/app/"], ["Sign in", "/account/sign-in"],
                                         ["Create account", "/account/create"]], structure["navLinks"]
        assert structure["menuToggle"]
    elif not accounts and width >= 1024:
        assert structure["navLinks"] == [["Features", "/#product"], ["Privacy", "/privacy"],
                                         ["How it works", "/#how-it-works"], ["Open chat", "/app/"]]


def test_structure_sections_are_in_the_required_order(structure):
    expected = ["section-hero", "section-entry", "section-premium", "section-how", "section-trust", "section-closing"]
    if not structure["accounts"]:
        expected.remove("section-premium")
    assert structure["sections"] == expected
    assert structure["sectionsInOrder"] and structure["footerLast"]
    tops = structure["sectionTops"]
    assert tops == sorted(tops), tops


def test_the_previous_repetitive_sections_are_gone(structure):
    # Phase 4B replaced the old composition: the four-capability grid (the starters already name them), the privacy
    # promise, the four-stage flow, the memory transcript, the two explanation columns and the paused mobile app.
    assert structure["removed"] == [], structure["removed"]
    page = structure["pageText"].lower()
    for gone in ("kalillac ai app in development", "mobile app in progress", "temporary memory you can test yourself",
                 "your conversation has boundaries", "your conversation stays temporary", "powerful tools for real work",
                 "remember for me that my business name"):
        assert gone not in page, gone


def test_structure_has_no_horizontal_overflow(structure):
    width = structure["innerWidth"]
    if structure["zoom"]:
        # Real 200% zoom: half the window's CSS width, two device pixels per CSS pixel.
        assert structure["dpr"] == 2 and width <= structure["size"][0] / 2, (width, structure["dpr"])
    else:
        assert (width, structure["dpr"]) == (structure["size"][0], 1)
    assert structure["docScrollWidth"] <= width and structure["bodyScrollWidth"] <= width


def test_structure_desktop_first_screen_shows_the_working_message_box(structure):
    if structure["innerWidth"] < 1440:
        pytest.skip("the composed first screen applies at 1440 x 900 and wider")
    # The real message box and its Send button are on the first screen, just over the hero's edge.
    assert structure["shellTopInViewport"] >= structure["headerBottom"], structure
    assert structure["shellBottomInViewport"] <= structure["innerHeight"], structure
    assert structure["sendBottomInViewport"] <= structure["innerHeight"], structure
    assert structure["iframes"] == 0


def test_the_hero_shows_real_document_pages_where_files_are_offered(structure):
    if not structure["files"]:
        assert structure["heroDocs"] == [] and structure["heroDocsLabel"] is None
        return
    docs = structure["heroDocs"]
    assert len(docs) == 5 and all(d["loaded"] for d in docs), docs          # Word, Excel, two slides, PDF.
    assert all(d["width"] and d["height"] and d["loading"] == "auto" for d in docs), docs
    assert structure["heroDocsInHero"] is True
    assert "made by Kalillac’s document engines" in structure["heroDocsLabel"]


def test_the_premium_showcase_offers_the_four_genuine_samples(structure):
    if not structure["accounts"]:
        assert structure["samples"] == [] and structure["premiumLink"] is None
        assert "Premium" not in structure["pageText"]
        return
    if not structure["files"]:
        # Premium is offered (accounts), but there is no document to show: no gallery, no download.
        assert structure["samples"] == [] and structure["premiumLink"] == "/account/premium"
        return
    samples = structure["samples"]
    assert [s["testid"] for s in samples] == ["sample-word", "sample-excel", "sample-powerpoint", "sample-pdf"]
    assert [s["title"] for s in samples] == ["Website Development Proposal", "Small Business Operating Budget",
                                             "Understanding Artificial Intelligence", "Cybersecurity Risk Assessment"]
    assert [s["download"][0] for s in samples] == [
        "/samples/kalillac-sample-website-proposal.docx", "/samples/kalillac-sample-operating-budget.xlsx",
        "/samples/kalillac-sample-understanding-ai.pptx", "/samples/kalillac-sample-cybersecurity-assessment.pdf"]
    for sample in samples:
        href, downloadable, label = sample["download"]
        assert downloadable and label.startswith("Download the ") and (" KB" in label or " MB" in label), sample
        assert sample["preview"].startswith("Preview the "), sample
        assert sample["image"][0] and sample["image"][1] and sample["image"][2] == "lazy", sample
    # Labelled for what they are: engine outputs from prepared specifications, never a live answer to a prompt.
    assert structure["galleryLine"] == "Sample outputs from Kalillac’s document-generation engines."
    assert "prepared specifications" in structure["provenance"] and "fictional businesses" in structure["provenance"]
    assert "Microsoft Office renderings of the same files" in structure["provenance"]
    assert structure["premiumLink"] == "/account/premium"
    page = structure["pageText"]
    for invented in ("$", "/month", "per month", "Pricing", "free trial", "unlimited"):
        assert invented not in page, invented


def test_the_three_ways_to_use_kalillac_are_accurate(structure):
    if not structure["accounts"]:
        assert structure["plans"] == []
        return
    plans = dict(structure["plans"])
    assert list(plans) == ["plan-none", "plan-free", "plan-premium"]
    # Owner-approved reference 1 (2026-12-03): Start immediately, Make it yours, Kalillac Premium.
    # (words() joins the card's text without separators.)
    assert plans["plan-none"].startswith("Start immediatelyNo account required.") and "Temporary chat" in plans["plan-none"]
    # Spaces belong to every signed-in account (no paid gate): never presented as Premium-only.
    assert plans["plan-free"].startswith("Make it yoursCreate a free account.")
    assert "Spaces to save conversations by project" in plans["plan-free"]
    assert "Everything in a temporary chat" in plans["plan-free"]
    assert ("Create Word, Excel, PowerPoint and PDF files" in plans["plan-premium"]) == structure["files"]
    # Deep is reserved for Premium by the plan facts (/api/plan reasoning.premium_only).
    assert "Access advanced reasoning (Deep)" in plans["plan-premium"] and "Deep" not in plans["plan-free"]
    assert "Create Word" not in plans["plan-free"] and "Upload" not in plans["plan-free"]
    # No unbuilt benefit is advertised.
    assert "Priority" not in structure["pageText"] and "priority" not in structure["pageText"]


def test_one_privacy_section_tells_temporary_saved_and_stored_apart(structure):
    trust = {key: (title, text) for key, title, text in structure["trust"]}
    assert list(trust) == (["trust-temporary"] + (["trust-spaces"] if structure["accounts"] else [])
                           + (["trust-files"] if structure["files"] else []) + ["trust-providers"])
    title, text = trust["trust-temporary"]
    assert title == "Temporary chat sessions"
    assert text.startswith("Use Kalillac with or without an account." if structure["accounts"] else "No account needed.")
    assert "isn’t saved to an account" in text and "not immediate deletion" in text and MEMORY_SENTENCE in text
    if structure["accounts"]:
        assert trust["trust-spaces"][1] == "Conversations you start in a Space are saved to your account until you delete them."
    if structure["files"]:
        # Phase 4B corrections: available for 30 days (FileStore's availability period), not "stored for 30 days":
        # removal from storage follows on a schedule (kalillac_files/retention.py).
        files = trust["trust-files"][1]
        assert files == ("Files you upload and documents Kalillac creates are available in your account for 30 days, "
                         "including files from temporary conversations. You can delete them sooner in My Files; after "
                         "the availability period ends, a scheduled cleanup removes them from storage."), files
        assert "stored in your account for 30 days" not in structure["pageText"]
    providers = trust["trust-providers"][1]
    assert "OpenAI generates answers" in providers and "Brave or Tavily" in providers
    assert structure["privacySections"] == 1 and structure["privacyLink"] == "/privacy"


# How it works (2026-12-04): the route a request takes. Kalillac sits between the customer and the AI provider in
# both directions; the answer comes back through Kalillac, never straight from OpenAI to the customer.
HOW_STEPS = ["Your Prompt", "Kalillac AI", "Web Research — When Needed", "OpenAI", "Back through Kalillac",
             "Your Response"]
HOW_NOT_SAID = ("stream", "directly to you", "end-to-end", "end to end", "encrypted at rest", "every message",
                "every request")


def test_how_it_works_follows_the_request_through_kalillac(structure):
    assert structure["steps"] == HOW_STEPS
    text = structure["howText"]
    for claim in HOW_NOT_SAID:
        assert claim not in text, claim
    assert "Brave first, with Tavily as a fallback." in text
    assert "When an AI answer is needed" in text                 # not every action goes to OpenAI
    # Encryption in transit only, and a plain-HTTP page (this harness, the local preview) is never shown as HTTPS.
    assert "HTTPS encrypts these connections in transit." in structure["howNote"]
    assert structure["howPrivacy"] == "/privacy"
    plain = structure["href"].startswith("http:")
    assert structure["howBadges"] == [["Local HTTP" if plain else "HTTPS", "false" if plain else "true"],
                                      ["HTTPS", "true"]]
    assert ("This local preview uses plain HTTP." in structure["howNote"]) == plain
    assert structure["howOverflow"] == 0
    wires = structure["howWires"]
    if structure["innerWidth"] < 1181:
        assert wires is None                                     # the vertical layout draws no desktop connectors
        return
    assert wires["paths"] == ["m-wire m-wire-send", "m-wire m-wire-ask", "m-wire m-wire-answer", "m-wire m-wire-deliver",
                              "m-wire m-wire-branch m-wire-out", "m-wire m-wire-branch m-wire-back"], wires["paths"]
    (sx, sy), (ex, ey) = wires["deliver"]
    kl, kt, kr, kb = wires["kalillac"]
    ol, ot, orr, ob = wires["openai"]
    rl, rt, rr, rb = wires["response"]
    assert kl < sx < kr and kb - 1 <= sy, (wires["deliver"], wires["kalillac"])   # leaves Kalillac's base
    assert rl < ex < rr and rb - 1 <= ey <= rb + 24, (wires["deliver"], wires["response"])  # arrives at the answer
    assert not (ol - 1 <= sx <= orr + 1), "the answer must not start at OpenAI"


def test_how_it_works_and_the_closing_action(structure):
    assert structure["steps"] == HOW_STEPS
    closing = structure["closing"]
    assert closing[0] == ["Open chat", "/app/"]
    assert closing[1:] == ([["Create an account", "/account/create"]] if structure["accounts"] else [])


# What a deployment does not offer is never promised (Phase 4B corrections: Codex found "download a file" under
# How it works on an accounts deployment without files).
FILE_PROMISES = ("download a file", "download them", "Word, Excel", "PowerPoint", "Upload", "upload", "attach a file",
                 "files you attach", "Your files", "My Files", "documents Kalillac creates", "Create Documents")
SPACE_TRANSFER = ("keep the conversation in a Space", "move this conversation", "save this conversation",
                  "keep your work in Spaces")


def test_no_capability_the_deployment_lacks_is_advertised(structure):
    page = structure["pageText"]
    if not structure["files"]:
        for promise in FILE_PROMISES:
            assert promise not in page, promise
    if not structure["accounts"]:
        for promise in ("Space", "Premium", "account to"):
            assert promise not in page, promise
    # A temporary conversation is never said to move into a Space: Spaces start saved conversations.
    for claim in SPACE_TRANSFER:
        assert claim not in page, claim
    steps = structure["steps"]
    assert steps == HOW_STEPS


def test_the_footer_names_the_company(structure):
    assert structure["footer"] == "© 2026 Aroge Tech LLC. All rights reserved. · Adults 18+"
    assert structure["company"].startswith("Aroge Tech LLC")
    # Owner direction 2026-12-03: Open chat, Features, Premium (accounts only), Privacy and Terms; then Premium terms
    # (accounts only, 2026-12-09). No Help Center link while /faq is not part of the release (it would be a broken
    # destination).
    assert structure["footerLinks"] == ([["Open chat", "/app/"], ["Features", "/#product"], ["How it works", "/#how-it-works"]]
                                        + ([["Premium", "/account/premium"]] if structure["accounts"] else [])
                                        + [["Privacy", "/privacy"], ["Terms", "/terms"]]
                                        + ([["Premium terms", "/premium-terms"]] if structure["accounts"] else [])),         structure["footerLinks"]


def test_every_image_reserves_its_space(structure):
    assert structure["imagesWithoutSize"] == 0


def test_page_makes_no_absolute_privacy_claims(structure):
    text = structure["pageText"].lower()
    for claim in FORBIDDEN_CLAIMS:
        assert not makes_claim(text, claim), claim
    assert "anonymous" not in text


def test_structure_loads_without_sending_or_navigating(structure):
    # Phase 4B corrections: an accounts deployment asks the one question the account pages ask (who is signed in);
    # nothing else is requested, and without accounts nothing at all.
    assert structure["requests"] == (["/api/account/me"] if structure["accounts"] else []), structure["requests"]
    assert structure["path"] == "/" and "#" not in structure["href"]


def test_reduced_motion_leaves_nothing_animating(structure):
    if not structure["reduced"]:
        pytest.skip("reduced-motion viewport only")
    assert structure["animations"] == 0


ZOOM_CLIPPING = r"""
// Visible elements outside the viewport horizontally, ignoring content inside
// a deliberate horizontal scroller (the code demos), visually hidden text and
// inert decoration.
const scrollers = [...document.querySelectorAll('*')].filter(e => e !== document.documentElement
  && e !== document.body && ['auto', 'scroll'].includes(getComputedStyle(e).overflowX));
const inScroller = el => scrollers.some(s => s !== el && s.contains(el));
const name = el => el.tagName + '.' + (typeof el.className === 'string' ? el.className : el.className.baseVal);
const out = [];
for (const el of document.body.querySelectorAll('*')) {
  const s = getComputedStyle(el), b = el.getBoundingClientRect();
  if (s.display === 'none' || s.visibility === 'hidden' || b.width === 0 || b.height === 0) continue;
  if (el.closest('.sr-only, [aria-hidden="true"], .orbital-wrap, .hero-signal-line, .phone-stage')) continue;
  if (s.pointerEvents === 'none' && s.position === 'absolute') continue;
  if (inScroller(el)) continue;
  if (b.left < -1 || b.right > innerWidth + 1) out.push(name(el) + ' [' + Math.round(b.left) + ', ' + Math.round(b.right) + ']');
}
return out.slice(0, 20);
"""


def press(page: Page, key: str, code: str, vk: int, text: str | None = None):
    down = {"type": "keyDown", "key": key, "code": code, "windowsVirtualKeyCode": vk}
    if text is not None:
        down["text"] = text
    page.dt.call("Input.dispatchKeyEvent", down, page.session)
    page.dt.call("Input.dispatchKeyEvent", {"type": "keyUp", "key": key, "code": code,
                                            "windowsVirtualKeyCode": vk}, page.session)


def check_composer_padding_shows_text_cursor_and_focuses_the_field(composer):
    for name, result in composer["padding"].items():
        before, after = result["before"], result["after"]
        # The point really is the composer's own padding, and it shows the
        # text cursor.
        assert before["probe"] == {"id": "composer-shell", "cursor": "text"}, (name, before)
        assert before["state"]["focused"] is False, name
        # The press focused the real field and changed nothing else.
        assert after["focused"] is True, (name, after)
        assert after["value"] == "" and after["requests"] == [], (name, after)


def check_padding_press_keeps_a_draft_unchanged(composer):
    state = composer["paddingWithDraft"]

    assert state["focused"] is True
    assert state["value"] == "draft text"
    assert state["requests"] == []


def check_clicking_the_field_keeps_native_caret_placement(composer):
    start, end = composer["fieldClickStart"], composer["fieldClickEnd"]

    assert start["focused"] and end["focused"]
    assert start["value"] == end["value"] == "hello world"
    assert (start["selectionStart"], start["selectionEnd"]) == (0, 0)
    assert (end["selectionStart"], end["selectionEnd"]) == (11, 11)
    assert end["requests"] == []


def check_send_click_is_not_intercepted(composer):
    enabled, after = composer["sendEnabled"], composer["afterSend"]

    assert enabled["disabled"] is False and enabled["cursor"] == "pointer"
    assert enabled["state"]["requests"] == []
    # One real send of the draft, exactly once; the field is cleared by send.
    assert after["requests"] == [{"message": "Send test", "history": [], "session_id": None}]
    assert after["users"] == ["Send test"]
    assert after["value"] == ""


def check_composer_cursor_and_caret_are_explicit_and_visible(composer):
    geometry = composer["geometry"]

    assert geometry["shellCursor"] == "text" and geometry["inputCursor"] == "text"
    assert geometry["caretColor"] == geometry["inputColor"] and geometry["caretColor"].startswith("rgb(")
    light, dark = sorted((luminance(geometry["caretColor"]), luminance(geometry["shellBackground"])))
    assert (dark + 0.05) / (light + 0.05) >= 7


def check_composer_box_has_a_hover_cue(composer):
    assert composer["borderIdle"] != composer["borderHover"], (composer["borderIdle"], composer["borderHover"])


def check_composer_pages_have_no_horizontal_overflow(composer):
    for snapshot in (composer["geometry"], composer["afterSend"]):
        assert snapshot["docScrollWidth"] <= snapshot["innerWidth"] == composer["size"][0]


# --- a real conversation on a direct /app/ visit -----------------------------------------------------

LAYOUT = r"""
const c = window.__cx, d = document, conv = d.getElementById('conversation');
const cs = el => getComputedStyle(el);
const rect = el => { const b = el.getBoundingClientRect(); return [Math.round(b.left), Math.round(b.top), Math.round(b.width), Math.round(b.height)]; };
return {
  path: location.pathname, href: location.href, historyLength: history.length,
  scrollY: Math.round(window.scrollY), innerWidth, innerHeight,
  docScrollWidth: d.documentElement.scrollWidth,
  appHeight: Math.round(d.querySelector('.app').getBoundingClientRect().height),
  users: [...d.querySelectorAll('#thread .msg-user .bubble')].map(b => b.textContent),
  assistantRows: d.querySelectorAll('#thread .msg-assistant').length,
  notes: [...d.querySelectorAll('#thread .error-note, #thread .notice-note')].map(n => n.textContent),
  actions: [...d.querySelectorAll('#thread .msg-action span')].map(s => s.textContent),
  conv: { overflowY: cs(conv).overflowY, scrollHeight: conv.scrollHeight, clientHeight: conv.clientHeight,
          scrollTop: Math.round(conv.scrollTop), rect: rect(conv) },
  docScroll: [d.scrollingElement.scrollHeight, d.scrollingElement.clientHeight],
  composer: c.abs(d.getElementById('composer-shell')), send: c.abs(d.getElementById('send-btn')),
  sendIsStop: d.getElementById('send-btn').classList.contains('is-stop'),
  emptyPresent: !!d.getElementById('empty') && d.getElementById('empty').isConnected,
  sendCursor: cs(d.getElementById('send-btn')).cursor,
  requests: (window.__HANDOFF_CHILD__ || {requests: []}).requests.map(r => r.body.message),
};
"""

LABELS = ("idle", "afterInvalid", "firstImmediate", "firstReplied", "longReplied", "afterError",
          "inFlight", "afterStop", "readingEarlier")

# Waits until the chat is (or is no longer) busy and the transcript has held
# still -- position and size -- for 300 ms: the transcript scrolls smoothly,
# so a snapshot at a fixed time can land mid-scroll. Returns the milliseconds
# it took, or -1 after 5 seconds.
SETTLE = r"""
const conv = document.getElementById('conversation'), send = document.getElementById('send-btn');
const frame = () => new Promise(resolve => requestAnimationFrame(() => resolve()));
const start = performance.now();
let last = '', since = start;
while (performance.now() - start < 5000) {
  await frame();
  const busy = send.classList.contains('is-stop'), now = performance.now();
  const state = [busy, conv.scrollTop, conv.scrollHeight, conv.clientHeight].join();
  if (state !== last) { last = state; since = now; }
  else if (busy === BUSY && now - since >= 300) return Math.round(now - start);
}
return -1;"""


def send_prompt(page: Page, text: str):
    page.eval(f"window.__cx.setValue({json.dumps(text)}); return true;")
    box = page.eval("return window.__cx.abs(window.__cx.el('send-btn'));")
    page.click(box["left"] + box["width"] / 2, box["top"] + box["height"] / 2)


def run_conversation_scenario(page: Page) -> dict:
    """Invalid submissions, then a real multi-turn conversation -- a reply, a
    long reply, a service error, a request stopped with Stop -- and reading
    earlier messages, with the workspace measured after each step."""
    r: dict = {}
    page.eval(COMPOSER_HELPERS)
    page.eval("""for (let i = 0; i < 400 && !(window.__cx.doc() && window.__cx.el('composer-input')); i++)
        await window.__cx.wait(25);
      await window.__cx.wait(400); return true;""")
    layout = lambda: page.eval(LAYOUT)
    r["settled"] = {}

    def settled(label: str, busy: bool = False) -> dict:
        r["settled"][label] = page.eval(SETTLE.replace("BUSY", "true" if busy else "false"))
        return layout()

    r["initial"] = layout()
    r["idle"] = settled("idle")

    # ---- invalid submissions send nothing ------------------------------------------------------
    send_prompt(page, "")                                     # disabled Send, empty composer
    time.sleep(0.2)
    page.eval("window.__cx.setValue('   '); window.__cx.el('composer-input').focus(); return true;")
    for kind in ("keyDown", "keyUp"):
        page.dt.call("Input.dispatchKeyEvent", {"type": kind, "key": "Enter", "code": "Enter",
                                                "windowsVirtualKeyCode": 13}, page.session)
    page.eval("window.__cx.el('send-btn').click(); return true;")  # whitespace-only via the button
    r["afterInvalid"] = settled("afterInvalid")

    # ---- a real multi-turn conversation in the same workspace -----------------------------------
    send_prompt(page, "First question")
    time.sleep(0.06)
    r["firstImmediate"] = layout()                            # the scripted reply takes 300 ms
    r["firstReplied"] = settled("firstReplied")

    send_prompt(page, "LONG: please write a long answer")
    r["longReplied"] = settled("longReplied")

    send_prompt(page, "ERROR: this one fails")
    r["afterError"] = settled("afterError")

    send_prompt(page, "HANG: wait for Stop")
    r["inFlight"] = settled("inFlight", busy=True)
    stop = r["inFlight"]["send"]
    page.click(stop["left"] + stop["width"] / 2, stop["top"] + stop["height"] / 2)
    r["afterStop"] = settled("afterStop")

    # Reading earlier messages is not interrupted: no new message, no yank.
    page.eval("document.getElementById('conversation').scrollTop = 0; return true;")
    r["readingEarlier"] = settled("readingEarlier")
    return r


@pytest.fixture(scope="module", params=["desktop", "mobile"])
def app_conversation(request, tmp_path_factory):
    browser = require_browser_and_build()
    viewport = request.param
    profile = tmp_path_factory.mktemp(f"edge-app-conversation-{viewport}")
    site = Site()
    site.child_passive = True

    with site.http:
        with browser_page(browser, profile, VIEWPORTS[viewport], viewport == "mobile") as (devtools, session):
            page = Page(devtools, session)
            devtools.call("Page.navigate", {"url": site.http.origin + "/app/"}, session)
            time.sleep(0.5)
            result = run_conversation_scenario(page)

    shutil.rmtree(profile, ignore_errors=True)
    result["viewport"], result["size"] = viewport, VIEWPORTS[viewport]
    return result


def assert_usable_workspace(snap):
    # The chat fills the window; the transcript is the only vertical scroller
    # and the composer sits fully visible at the bottom.
    assert abs(snap["appHeight"] - snap["innerHeight"]) <= 1
    assert snap["conv"]["overflowY"] == "auto"
    assert snap["docScroll"][0] <= snap["docScroll"][1] and snap["scrollY"] == 0
    composer = snap["composer"]
    assert 0 <= composer["top"] and composer["bottom"] <= snap["innerHeight"] + 1
    # The transcript ends above the composer.
    conv_bottom = snap["conv"]["rect"][1] + snap["conv"]["rect"][3]
    assert conv_bottom <= composer["top"] + 1, (conv_bottom, composer)
    assert snap["docScrollWidth"] <= snap["innerWidth"]


def test_direct_app_is_a_full_height_conversation(app_conversation):
    run = app_conversation
    width, height = run["size"]
    snap = run["afterStop"]

    assert run["initial"]["appHeight"] == height and run["initial"]["innerWidth"] == width
    assert snap["appHeight"] == height and snap["innerHeight"] == height
    # Every step, including reading earlier messages, keeps the composer in
    # view and the scrolling inside the transcript.
    for label in LABELS:
        assert_usable_workspace(run[label])
    # Every step settled -- the reply in, the transcript still -- well within 5 seconds.
    assert all(ms >= 0 for ms in run["settled"].values()), run["settled"]
    # A long reply overflows the transcript, which follows it to the end, as it
    # does every completed reply, error and stop...
    long = run["longReplied"]
    assert long["conv"]["scrollHeight"] > long["conv"]["clientHeight"]
    for label in ("firstReplied", "longReplied", "afterError", "afterStop"):
        conv = run[label]["conv"]
        assert conv["scrollTop"] + conv["clientHeight"] >= conv["scrollHeight"] - 2, (label, conv)
    # ...and earlier messages stay readable: scrolled back to the top, nothing moves it.
    assert run["readingEarlier"]["conv"]["scrollTop"] == 0
    assert run["readingEarlier"]["users"] == snap["users"] and run["readingEarlier"]["requests"] == snap["requests"]
    # From the first exchange on, the composer stays pinned at the same place.
    base = run["firstReplied"]["composer"]
    for label in ("firstReplied", "longReplied", "afterError", "afterStop", "readingEarlier"):
        composer = run[label]["composer"]
        assert abs(composer["bottom"] - base["bottom"]) <= 1 and abs(composer["top"] - base["top"]) <= 1, label
    assert run["inFlight"]["sendIsStop"] is True and run["inFlight"]["sendCursor"] == "pointer"
    assert run["afterInvalid"]["requests"] == []
    assert run["idle"]["emptyPresent"] and not run["firstReplied"]["emptyPresent"]
    # Nothing navigates or adds history.
    for label in LABELS:
        assert run[label]["path"] == "/app/" and run[label]["historyLength"] == run["idle"]["historyLength"], label


def test_direct_app_conversation_turns_errors_stop_and_invalid_submissions(app_conversation):
    run = app_conversation
    # Invalid and empty submissions send nothing and leave the starting state.
    invalid = run["afterInvalid"]
    assert invalid["requests"] == [] and invalid["users"] == [] and invalid["assistantRows"] == 0
    assert invalid["emptyPresent"] is True
    # The first prompt is sent once and answered in place.
    assert run["firstImmediate"]["requests"] == ["First question"]
    assert run["firstImmediate"]["users"] == ["First question"] and run["firstImmediate"]["assistantRows"] == 1
    assert run["firstReplied"]["actions"][:2] == ["Copy", "Retry"]
    # Errors and Stop keep the conversation; a new send replaces a failed exchange on screen.
    assert run["afterError"]["notes"][-1] == "Kalillac is temporarily unavailable. Please try again shortly."
    assert run["afterError"]["users"] == ["First question", "LONG: please write a long answer",
                                          "ERROR: this one fails"]
    assert run["afterStop"]["notes"][-1] == "Stopped."
    assert run["afterStop"]["users"] == ["First question", "LONG: please write a long answer", "HANG: wait for Stop"]
    assert run["afterStop"]["assistantRows"] == 3
    assert run["afterStop"]["actions"].count("Copy") == 2 and "Retry" in run["afterStop"]["actions"]
    assert run["afterStop"]["requests"] == ["First question", "LONG: please write a long answer",
                                            "ERROR: this one fails", "HANG: wait for Stop"]
    assert run["afterStop"]["sendIsStop"] is False
    # The starting state is gone from the first message on.
    for label in LABELS[2:]:
        assert run[label]["emptyPresent"] is False, label


def test_padding_handler_is_scoped_and_never_intercepts_controls():
    source = (REPO / "frontend" / "app.js").read_text(encoding="utf-8")
    css = (REPO / "frontend" / "app.css").read_text(encoding="utf-8")
    handler = source[source.index('composerShell.addEventListener("mousedown"'):]
    handler = handler[: handler.index("});") + 3]

    assert 'var composerShell = document.getElementById("composer-shell");' in source
    # The only document-level press listener is the file menu's own outside-press close (Phase 3D). Since the
    # owner-approved /app/ navigation (51a8e0d) the phone sheet registers that same listener on its own path.
    presses = re.findall(r'document\.addEventListener\("mousedown", ([^)]*)\)', source)
    assert presses and set(presses) == {"onFileMenuOutside, true"}, presses
    assert 'document.addEventListener("mousedown", onFileMenuOutside, true);' in source
    assert "document.addEventListener('click'" not in source
    assert "if (target && target.closest && target.closest(COMPOSER_CONTROLS)) return;" in handler
    assert "input.focus({ preventScroll: true });" in handler
    for forbidden in (".click()", "dispatchEvent", "send(", "input.value"):
        assert forbidden not in handler, forbidden
    for control in ("button", "a[href]", "input", "textarea", "select", "label", "[contenteditable]"):
        assert control in source[source.index("var COMPOSER_CONTROLS"):source.index("composerShell.addEventListener")]
    shell_rule = css[css.index(".composer-shell {"):]
    assert "cursor: text;" in shell_rule[: shell_rule.index("}")]
    field_rule = css[css.index(".composer textarea {"):]
    field_rule = field_rule[: field_rule.index("}")]
    assert "caret-color: var(--ink);" in field_rule and "cursor: text;" in field_rule


def test_example_prompts_only_fill_the_composer_in_source():
    from html.parser import HTMLParser
    class Starters(HTMLParser):
        def __init__(self):
            super().__init__(); self.cards = []
        def handle_starttag(self, tag, attributes):
            a = dict(attributes)
            if tag == "button" and "hint" in a.get("class", "").split():
                self.cards.append((a["aria-label"], a["data-prompt"], a["type"]))
    parser = Starters(); parser.feed(INDEX_HTML.read_text(encoding="utf-8"))
    assert parser.cards == [(label, prompt, "button") for label, prompt in zip(TASK_LABELS, EXAMPLE_PROMPTS)]
    chat = APP_JS.read_text(encoding="utf-8")
    handler = chat[chat.index('var hints = document.querySelectorAll(".hint");'):]
    handler = handler[handler.index('addEventListener("click"'):]
    handler = handler[:handler.index("});") + 3]
    assert 'input.value = this.getAttribute("data-prompt") || "";' in handler
    assert "input.focus();" in handler
    assert "send(" not in handler and ".submit" not in handler and "requestSubmit" not in handler


HOME_SOURCES = (SITE / "src" / "home" / "home-sections.tsx", SITE / "src" / "home" / "document-showcase.tsx")


def test_homepage_source_makes_no_absolute_claims_and_respects_reduced_motion():
    app = APP_TSX.read_text(encoding="utf-8")
    css = SITE_CSS.read_text(encoding="utf-8")
    # The homepage's own composition (App.tsx) and its sections (site/src/home); Privacy and Terms are separate routes.
    home = (app[app.index("const OFFER: Offer"):app.index("type DocSectionProps")] +
            "".join(path.read_text(encoding="utf-8") for path in HOME_SOURCES)).lower()
    for claim in FORBIDDEN_CLAIMS:
        assert not makes_claim(home, claim), claim
    for icon in ("padlock", "lock-icon", "<lock", "lockkeyhole"):
        assert icon not in home, icon
    assert "anonymous" not in home and "anonymity" not in home
    # The server-memory caveat is stated once, in the one privacy section.
    assert home.count(MEMORY_SENTENCE.lower()) == 1
    assert css.count("@media (prefers-reduced-motion: reduce)") >= 1
    assert re.search(r"@media \(prefers-reduced-motion: no-preference\) \{[^}]*animation", css)
    # No continuous motion on the homepage: its decoration is still, so nothing needs to pause. The one motion is How
    # it works (owner-approved 2026-12-04), checked rule by rule in test_homepage_motion_is_only_the_approved_motion.
    assert motion_problems(css) == []


# ---- Homepage motion, rule by rule (How it works acceptance corrections, 2026-12-04) ----------------------------
# Every rule in the site stylesheet that sets any animation property is walked through its enclosing at-rules, and
# every selector of a comma-separated list is checked on its own. Allowed: How it works' one pass (selectors under
# `.m-flow.is-playing` or `.m-flow.is-playing.is-wide`, directly inside prefers-reduced-motion: no-preference and under
# no width query, so a resize can never switch or restart an animation before the script ends the pass), and
# the two behaviours that predate it -- the mobile navigation menu's entrance (k-menu-in, no-preference only) and the
# site-wide reduced-motion rule that cuts every animation to one near-instant iteration. Every animation plays exactly
# one iteration.
FLOW_WIDE_QUERY = "(min-width: 1181px)"
NO_PREFERENCE = "@media (prefers-reduced-motion: no-preference)"
FLOW_KEYFRAMES = ("m-flow-draw", "m-flow-pulse", "m-flow-tick", "m-flow-lit", "m-flow-arrive", "m-flow-rise")
APPROVED_KEYFRAMES = {"k-menu-in", *FLOW_KEYFRAMES}


def css_blocks(css: str):
    """(enclosing at-rules, prelude, body) for every style rule and @keyframes block, in source order."""
    css = re.sub(r"/\*.*?\*/", "", css, flags=re.S)
    found, stack, pos, prelude_start = [], [], 0, 0
    while pos < len(css):
        ch = css[pos]
        if ch == "{":
            prelude = " ".join(css[prelude_start:pos].split())
            if prelude.startswith("@keyframes"):
                depth, end = 1, pos + 1
                while depth:
                    depth += {"{": 1, "}": -1}.get(css[end], 0)
                    end += 1
                found.append((tuple(stack), prelude, css[pos + 1:end - 1]))
                pos = prelude_start = end
                continue
            if prelude.startswith("@"):
                stack.append(prelude)
                pos = prelude_start = pos + 1
                continue
            end = css.index("}", pos)
            found.append((tuple(stack), prelude, css[pos + 1:end]))
            pos = prelude_start = end + 1
            continue
        if ch == "}":
            if stack:
                stack.pop()
            pos = prelude_start = pos + 1
            continue
        if ch == ";" and css[prelude_start:pos].strip().startswith("@"):
            pos = prelude_start = pos + 1
            continue
        pos += 1
    return found


def top_level_split(text: str) -> list[str]:
    parts, depth, current = [], 0, ""
    for ch in text:
        depth += {"(": 1, ")": -1}.get(ch, 0)
        if ch == "," and depth == 0:
            parts.append(current.strip())
            current = ""
        else:
            current += ch
    return [part for part in (*parts, current.strip()) if part]


def animation_declarations(body: str) -> list[tuple[str, str]]:
    return [(name.strip().lower(), value.strip()) for name, value in
            (d.split(":", 1) for d in body.split(";") if ":" in d) if name.strip().lower().startswith("animation")]


NUMBER = r"[+-]?(?:\d+\.?\d*|\.\d+)(?:[eE][+-]?\d+)?"
EASING_FUNCTIONS = ("cubic-bezier", "steps", "linear")
MATH_FUNCTIONS = ("calc", "min", "max", "clamp", "round", "mod", "rem", "abs", "sign", "exp", "pow", "sqrt", "log",
                  "hypot", "sin", "cos", "tan", "asin", "acos", "atan", "atan2")


def top_level_tokens(text: str) -> list[str]:
    tokens, depth, current = [], 0, ""
    for ch in text:
        depth += {"(": 1, ")": -1}.get(ch, 0)
        if ch.isspace() and depth == 0:
            if current:
                tokens.append(current)
            current = ""
        else:
            current += ch
    return [*tokens, current] if current else tokens


def custom_properties(css: str) -> dict[str, list[str]]:
    """Every value each custom property is given anywhere in the stylesheet."""
    found: dict[str, list[str]] = {}
    for _, _, body in css_blocks(css):
        for name, value in re.findall(r"(--[\w-]+)\s*:\s*([^;]+)", body):
            found.setdefault(name, []).append(value.strip())
    return found


def count_problems(token: str, custom: dict[str, list[str]], seen=()) -> list[str]:
    """What in one top-level token of an animation value could make it play more than once."""
    token = token.strip()
    if token == "infinite":
        return ["infinite"]
    if re.fullmatch(NUMBER + r"m?s", token, re.I):
        return []                                            # a duration or a delay
    if re.fullmatch(NUMBER, token):
        return [] if token == "1" else [f"plays {token} times"]
    call = re.fullmatch(r"([\w-]+)\((.*)\)", token, re.S)
    if call:
        function, inside = call.group(1).lower(), call.group(2)
        if function in EASING_FUNCTIONS:
            return []
        if function == "var":
            name, _, fallback = inside.partition(",")
            name = name.strip()
            if name in seen:
                return [f"var({name}) refers to itself"]
            values = custom.get(name, []) + ([fallback] if fallback.strip() else [])
            if not values:
                return [f"var({name}) is never defined"]
            return [p for v in values for t in top_level_tokens(v) for p in count_problems(t, custom, (*seen, name))]
        if function in MATH_FUNCTIONS:
            return [] if re.search(r"\d(?:m?s)\b", inside) else [f"{token} may be an iteration count"]
        return [f"unrecognised function {token}"]
    return []                                                # a keyframes name or a keyword


def iteration_problems(name: str, value: str, custom: dict[str, list[str]] | None = None) -> list[str]:
    custom = custom or {}
    value = value.replace("!important", "").strip()
    if name == "animation-iteration-count":
        problems = []
        for layer in top_level_split(value):
            tokens = top_level_tokens(layer)
            if tokens != ["1"]:
                found = [p for t in tokens for p in count_problems(t, custom)]
                problems.append(f"{name}: {layer}" + (f" ({'; '.join(found)})" if found else ""))
        return problems
    if name != "animation":
        return [f"{name}: {p}" for t in top_level_tokens(value) for p in count_problems(t, custom)
                if "var(" in t] if name in ("animation-duration", "animation-delay") else []
    return [f"animation layer {layer!r}: {p}" for layer in top_level_split(value)
            for t in top_level_tokens(layer) for p in count_problems(t, custom)]


FLOW_SELECTOR = re.compile(r"\.m-flow\.is-playing(?:\.is-wide)?(?:\s*>\s*|\s+)(?P<rest>\S.*)")


def escapes_the_section(selector: str) -> bool:
    """True unless the selector can only match inside the playing How it works panel: it starts with exactly
    `.m-flow.is-playing` (or `.m-flow.is-playing.is-wide`) followed by a descendant or child combinator, and uses no
    sibling combinator (+ or ~) outside parentheses."""
    match = FLOW_SELECTOR.fullmatch(selector.strip())
    if not match:
        return True
    depth = 0
    for ch in match.group("rest"):
        depth += {"(": 1, ")": -1}.get(ch, 0)
        if depth == 0 and ch in "+~":
            return True
    return False


def motion_problems(css: str) -> list[str]:
    problems, used = [], set()
    blocks = css_blocks(css)
    custom = custom_properties(css)
    for context, prelude, body in blocks:
        if prelude.startswith("@keyframes"):
            name = prelude.split()[1]
            if name not in APPROVED_KEYFRAMES:
                problems.append(f"unapproved keyframes {name}")
            if any(word in body for word in ("filter", "blur")):
                problems.append(f"keyframes {name} animate a filter")
            continue
        declarations = animation_declarations(body)
        if not declarations:
            continue
        for name, value in declarations:
            problems += [f"{prelude}: {p}" for p in iteration_problems(name, value, custom)]
            if name in ("animation", "animation-name"):
                used.update(n for layer in top_level_split(value) for n in re.findall(r"[\w-]+", layer)
                            if n in APPROVED_KEYFRAMES or n.startswith(("m-", "k-")))
        selectors = top_level_split(prelude)
        if context == ("@media (prefers-reduced-motion: reduce)",) and selectors == ["*", "*::before", "*::after"]:
            continue                                     # the site-wide reduced-motion rule: one near-instant pass
        for selector in selectors:
            if selector == ".mobile-site-menu" and context == (NO_PREFERENCE,):
                continue                                 # the mobile navigation menu's entrance (predates How it works)
            if escapes_the_section(selector) or context != (NO_PREFERENCE,):
                problems.append(f"unapproved animation: {selector!r} in {context}")
        if any(word in body for word in ("filter", "blur")):
            problems.append(f"{prelude}: animates with a filter")
    missing = APPROVED_KEYFRAMES - {prelude.split()[1] for _, prelude, _ in blocks if prelude.startswith("@keyframes")}
    if missing:
        problems.append(f"approved keyframes missing: {sorted(missing)}")
    return problems


def test_homepage_motion_is_only_the_approved_motion():
    css = SITE_CSS.read_text(encoding="utf-8")
    assert motion_problems(css) == []
    blocks = css_blocks(css)
    # The approved behaviours are still there: the mobile menu's entrance and How it works' one pass, which uses every
    # one of its keyframes.
    menu = [b for c, p, b in blocks if p == ".mobile-site-menu" and c == (NO_PREFERENCE,)]
    assert len(menu) == 1 and "k-menu-in" in menu[0] and "both" in menu[0]
    flow_names = {n for c, p, b in blocks if p.startswith(".m-flow.is-playing")
                  for _, v in animation_declarations(b) for n in re.findall(r"m-flow-[\w-]+", v)}
    assert flow_names == set(FLOW_KEYFRAMES), flow_names


@pytest.mark.parametrize("bad, expected", [
    # A comma-separated list that sneaks an unrelated selector in beside an approved one.
    ("@media (prefers-reduced-motion: no-preference) { .m-flow.is-playing .m-glow, .hero { animation: m-flow-draw 1s both; } }",
     "'.hero'"),
    # Repeats, infinitely or a fixed number of times.
    ("@media (prefers-reduced-motion: no-preference) { .m-flow.is-playing .m-glow { animation: m-flow-draw 1s infinite; } }",
     "infinite"),
    ("@media (prefers-reduced-motion: no-preference) { .m-flow.is-playing .m-glow { animation: m-flow-draw 1s 2 both; } }",
     "plays 2 times"),
    ("@media (prefers-reduced-motion: no-preference) { .m-flow.is-playing .m-glow { animation-iteration-count: 3; } }",
     "animation-iteration-count"),
    # How it works' motion outside the reduced-motion gate, or a new animation elsewhere.
    (".m-flow.is-playing .m-glow { animation: m-flow-draw 1s both; }", "unapproved animation"),
    ("@media (prefers-reduced-motion: no-preference) { .m-plan-card { animation: m-flow-rise 1s both; } }", "'.m-plan-card'"),
    ("@keyframes shimmer { to { opacity: 1; } }", "unapproved keyframes shimmer"),
    # A pass chosen by a width query: a resize would switch its animations before the script can end it.
    ("@media (prefers-reduced-motion: no-preference) { @media (max-width: 1180px) { .m-flow.is-playing .m-flow-step "
     "{ animation: m-flow-rise 1s both; } } }", "unapproved animation"),
    ("@media (prefers-reduced-motion: no-preference) { .m-flow.is-playing.is-tall .m-glow { animation: m-flow-draw 1s both; } }",
     "unapproved animation"),
    # Codex acceptance review, 2026-12-04: selectors that reach outside the section, and other spellings of "twice".
    ("@media (prefers-reduced-motion: no-preference) { .m-flow.is-playing + .unrelated { animation: m-flow-draw 1s both; } }",
     "'.m-flow.is-playing + .unrelated'"),
    ("@media (prefers-reduced-motion: no-preference) { .m-flow.is-playing ~ .hero { animation: m-flow-draw 1s both; } }",
     "'.m-flow.is-playing ~ .hero'"),
    ("@media (prefers-reduced-motion: no-preference) { .m-flow.is-playing .m-glow ~ .x { animation: m-flow-draw 1s both; } }",
     "unapproved animation"),
    ("@media (prefers-reduced-motion: no-preference) { .m-flow.is-playing:not(.x) .m-glow { animation: m-flow-draw 1s both; } }",
     "unapproved animation"),
    ("@media (prefers-reduced-motion: no-preference) { .m-flow.is-playing .m-glow { animation: m-flow-draw 1s 2e0 both; } }",
     "plays 2e0 times"),
    ("@media (prefers-reduced-motion: no-preference) { .m-flow.is-playing .m-glow { animation: m-flow-draw 1s calc(2) both; } }",
     "calc(2) may be an iteration count"),
    ("@media (prefers-reduced-motion: no-preference) { .m-flow.is-playing .m-glow { animation: m-flow-draw 1s 1.5 both; } }",
     "plays 1.5 times"),
    ("@media (prefers-reduced-motion: no-preference) { .m-flow.is-playing .m-glow { animation-iteration-count: calc(1 + 1); } }",
     "animation-iteration-count"),
    ("@media (prefers-reduced-motion: no-preference) { .m-flow.is-playing .m-glow { animation-iteration-count: 2e0; } }",
     "animation-iteration-count"),
    (":root { --m-twice: 2; } @media (prefers-reduced-motion: no-preference) { .m-flow.is-playing .m-glow "
     "{ animation: m-flow-draw 1s var(--m-twice) both; } }", "plays 2 times"),
    (":root { --k-dur-slow: infinite; }", "infinite"),
    ("@media (prefers-reduced-motion: no-preference) { .m-flow.is-playing .x { animation: m-flow-draw 1s both; filter: blur(2px); } }",
     "filter"),
])
def test_the_motion_check_rejects_what_it_must(bad, expected):
    """The rule walker itself: each of these, added to the real stylesheet, is reported."""
    problems = motion_problems(SITE_CSS.read_text(encoding="utf-8") + "\n" + bad + "\n")
    assert any(expected in p for p in problems), problems


def test_flow_breakpoint_is_one_query_shared_by_css_and_script():
    # The vertical route is the default; the wide layout starts at exactly FLOW_WIDE, in the stylesheet and in the
    # script that draws the connectors and cancels the motion, so no width (fractional ones included) gets neither.
    source = (SITE / "src" / "home" / "home-sections.tsx").read_text(encoding="utf-8")
    assert f"const FLOW_WIDE = '{FLOW_WIDE_QUERY}';" in source
    css = SITE_CSS.read_text(encoding="utf-8")
    flow = css[css.index("/* ---- How it works: what happens after Send"):css.index(".m-trust {")]
    queries = set(re.findall(r"@media ([^{]+?) \{", flow))
    assert queries == {"(max-width: 720px)", FLOW_WIDE_QUERY, f"{FLOW_WIDE_QUERY} and (max-width: 1320px)",
                       "(prefers-reduced-motion: no-preference)"}, queries
    assert "1180" not in flow



# ---- How it works plays once per page view, in a real browser ---------------------------------------------------
# A recorder notes every animation that starts on the page (which element, which keyframes) and samples every live
# animation's iteration count. The sequence must play once when the section is first seen and never again: not on
# scrolling back, not on resizing across the breakpoint (either way, any number of times), not on toggling reduced
# motion; a breakpoint crossing or reduced motion mid-sequence ends it for good; reduced motion when first seen means
# it never plays. The mobile navigation menu keeps its entrance animation.
FLOW_RECORDER = r"""
const fm = window.__fm = { starts: [], samples: [], changes: [], ids: new WeakMap(), next: 0 };
for (const q of ['(min-width: 1181px)', '(prefers-reduced-motion: reduce)'])
  matchMedia(q).addEventListener('change', e => fm.changes.push([q, e.matches, performance.now()]));
const owner = t => !t || !t.closest ? String(t) : t.closest('[data-testid="how-flow"]') ? 'flow'
  : t.closest('#mobile-site-menu') ? 'menu' : (t.getAttribute('class') || t.nodeName);
const id = t => { if (!fm.ids.has(t)) fm.ids.set(t, ++fm.next); return fm.ids.get(t); };
document.addEventListener('animationstart', e => fm.starts.push([e.animationName, owner(e.target), id(e.target),
  e.pseudoElement || '', performance.now()]), true);
fm.timer = setInterval(() => { for (const a of document.getAnimations()) {
  const t = a.effect && a.effect.target, k = `${a.animationName}|${owner(t)}|${a.effect.getComputedTiming().iterations}`;
  if (!fm.samples.includes(k)) fm.samples.push(k); } }, 50);
fm.flow = () => document.querySelector('[data-testid="how-flow"]');
// The moment a pass ends (the is-playing class leaves the element) and, two frames later, once that change has reached
// the styles: what was still running then and how many of the sequence's animations had started by then. An
// animationstart already queued in the frame that ended the pass is delivered after the change event, so that frame,
// not the change event, is where "nothing starts any more" begins.
fm.ends = []; fm.wasPlaying = false;
new MutationObserver(() => { const f = fm.flow(), playing = f.classList.contains('is-playing');
  if (fm.wasPlaying && !playing) { const at = performance.now();
    requestAnimationFrame(() => requestAnimationFrame(() => fm.ends.push({ at, settled: performance.now(),
      running: f.getAnimations({ subtree: true }).filter(a => a.playState === 'running').length,
      starts: fm.starts.filter(s => s[1] === 'flow').length }))); }
  fm.wasPlaying = playing; }).observe(fm.flow(), { attributes: true, attributeFilter: ['class', 'data-flow-motion'] });
fm.state = () => { const f = fm.flow();
  return { motion: f.getAttribute('data-flow-motion'), playing: f.classList.contains('is-playing'),
    running: f.getAnimations({ subtree: true }).filter(a => a.playState === 'running').length,
    wires: f.querySelectorAll('.m-flow-wires .m-flow-base path').length,
    spine: getComputedStyle(f.querySelector('.m-flow-spine')).display,
    flowStarts: fm.starts.filter(s => s[1] === 'flow').length, width: document.documentElement.getBoundingClientRect().width,
    overflow: document.documentElement.scrollWidth - document.documentElement.clientWidth }; };
fm.wait = ms => new Promise(r => setTimeout(r, ms));
fm.until = async (want, ms) => { const end = performance.now() + ms;
  while (performance.now() < end) { if (fm.state().motion === want) return true; await fm.wait(25); } return false; };
fm.show = () => document.getElementById('how-it-works').scrollIntoView({ block: 'start' });
return true;
"""
FLOW_STARTUP_GAP = r"""
(() => {
  const real = window.matchMedia.bind(window), forced = {};
  window.matchMedia = q => { const m = real(q);
    return new Proxy(m, { get(t, k) { if (k === 'matches' && q in forced) return forced[q];
      const v = t[k]; return typeof v === 'function' ? v.bind(t) : v; } }); };
  const RealIO = window.IntersectionObserver;
  window.IntersectionObserver = class extends RealIO {
    constructor(callback, options) {
      super((entries, observer) => {
        callback(entries, observer);
        const flip = window.__flipAfterSeen;
        if (flip && entries.some(e => e.isIntersecting)) {
          window.__flipAfterSeen = null;
          Object.assign(forced, flip);
          window.__gap = { flipped: Object.keys(flip), at: performance.now(),
            motion: document.querySelector('[data-testid="how-flow"]').getAttribute('data-flow-motion') };
        }
      }, options);
    }
  };
})();
"""
FLOW_SEQUENCE = {"desktop": ["m-flow-draw"] * 6 + ["m-flow-pulse"] + ["m-flow-tick"] * 4 + ["m-flow-lit", "m-flow-arrive"],
                 "vertical": ["m-flow-rise"] * 6 + ["m-flow-pulse"] + ["m-flow-tick"] * 4 + ["m-flow-lit", "m-flow-arrive"]}


@pytest.fixture(scope="module")
def flow_motion(tmp_path_factory):
    browser = require_browser_and_build()
    profile = tmp_path_factory.mktemp("edge-flow-motion")
    site = Site()
    site.marks = LAUNCH
    r: dict = {}

    with site.http:
        with browser_page(browser, profile, (1440, 900), False) as (devtools, session):
            page = Page(devtools, session)

            def metrics(width, height=900, mobile=False):
                devtools.call("Emulation.setDeviceMetricsOverride", {"width": width, "height": height,
                              "deviceScaleFactor": 1, "mobile": mobile}, session)

            def preference(value):
                devtools.call("Emulation.setEmulatedMedia", {"features": [
                    {"name": "prefers-reduced-motion", "value": value}]}, session)

            def fresh(width=1440, height=900, mobile=False, value="no-preference"):
                metrics(width, height, mobile)
                preference(value)
                devtools.call("Page.navigate", {"url": site.http.origin + "/"}, session)
                time.sleep(0.5)
                for _ in range(200):
                    try:
                        if page.eval("return !!document.querySelector('[data-testid=\"how-flow\"]');"):
                            break
                    except AssertionError:
                        pass
                    time.sleep(0.05)
                page.eval(FLOW_RECORDER)

            state = lambda: page.eval("return window.__fm.state();")
            show = lambda: page.eval("window.__fm.show(); return true;")
            until = lambda want, ms: page.eval(f"return await window.__fm.until('{want}', {ms});")
            starts = lambda: page.eval("return window.__fm.starts;")

            # A. Desktop: the whole pass once, then scrolling back, resizing across the breakpoint, reduced motion.
            fresh()
            r["A_idle"] = state()
            show()
            r["A_playing"] = until("playing", 3000)
            r["A_done"] = until("done", 12000)
            r["A_after"] = state()
            r["A_starts"] = starts()
            page.eval("window.scrollTo(0, 0); await window.__fm.wait(600); window.__fm.show(); "
                      "await window.__fm.wait(1500); return true;")
            r["A_scrolled"] = state()
            r["A_resized"] = []
            for width in (1100, 1180, 1181, 1440, 1024, 1181, 1180, 1440):
                metrics(width)
                time.sleep(0.5)
                show()
                time.sleep(0.4)
                r["A_resized"].append([width, state()])
            preference("reduce")
            time.sleep(0.6)
            r["A_reduced"] = state()
            preference("no-preference")
            time.sleep(1.5)
            r["A_unreduced"] = state()
            r["A_samples"] = page.eval("return window.__fm.samples;")
            r["A_final_starts"] = starts()

            # B. A breakpoint crossing mid-sequence ends it for good, at once.
            fresh()
            show()
            r["B_playing"] = until("playing", 3000)
            time.sleep(0.6)
            r["B_before"] = state()
            r["B_asked"] = page.eval("return performance.now();")     # Just before the layout is changed.
            metrics(1100)
            time.sleep(0.5)
            r["B_cancelled"] = state()
            time.sleep(5)
            r["B_later"] = state()
            metrics(1440)
            time.sleep(1)
            show()
            time.sleep(1)
            r["B_back"] = state()
            r["B_starts"], r["B_changes"] = starts(), page.eval("return window.__fm.changes;")
            r["B_ends"] = page.eval("return window.__fm.ends;")

            # C. Reduced motion turned on mid-sequence ends it for good; turning it off does not restart it.
            fresh()
            show()
            r["C_playing"] = until("playing", 3000)
            time.sleep(0.6)
            r["C_asked"] = page.eval("return performance.now();")     # Just before reduced motion is asked for.
            preference("reduce")
            time.sleep(0.5)
            r["C_cancelled"] = state()
            preference("no-preference")
            time.sleep(5)
            r["C_later"] = state()
            r["C_starts"], r["C_changes"] = starts(), page.eval("return window.__fm.changes;")
            r["C_ends"] = page.eval("return window.__fm.ends;")

            # D. Reduced motion when the section is first seen: it never plays, even after the preference changes.
            fresh(value="reduce")
            show()
            time.sleep(1)
            r["D_seen"] = state()
            preference("no-preference")
            time.sleep(2)
            r["D_after"] = state()

            # E. Phone: the vertical pass once; crossing to wide and back does not replay; the mobile menu animates.
            fresh(390, 844, True)
            show()
            r["E_playing"] = until("playing", 3000)
            r["E_done"] = until("done", 12000)
            r["E_after"] = state()
            r["E_starts"] = starts()
            for width, mobile in ((1440, False), (390, True)):
                metrics(width, 844, mobile)
                time.sleep(0.5)
                show()
                time.sleep(0.5)
            r["E_crossed"] = state()
            page.eval("window.scrollTo(0, 0); await window.__fm.wait(300); "
                      "document.querySelector('[data-testid=\"button-mobile-menu\"]').click(); "
                      "await window.__fm.wait(800); return true;")
            r["E_menu"] = [s for s in starts() if s[1] == "menu"]
            r["E_final"] = state()
            r["E_samples"] = page.eval("return window.__fm.samples;")

            # F. Startup: the layout or the motion preference changes between the moment the section is seen (when
            # both are read) and the moment the pass's listeners start. Real media changes cannot be timed into that
            # gap, so matchMedia reports a different answer from then on, with no change event, exactly as a change
            # made before any listener existed would look. The pass must end before it plays anything.
            devtools.call("Page.addScriptToEvaluateOnNewDocument", {"source": FLOW_STARTUP_GAP}, session)
            r["F"] = {}
            for case, flip in (("reduced", {"(prefers-reduced-motion: reduce)": True}),
                               ("narrow", {"(min-width: 1181px)": False})):
                fresh()
                page.eval(f"window.__flipAfterSeen = {json.dumps(flip)}; return true;")
                show()
                time.sleep(1.5)
                st = state()
                st["gap"] = page.eval("return window.__gap;")
                for width in (1100, 1440):
                    metrics(width)
                    time.sleep(0.5)
                    show()
                    time.sleep(0.5)
                st["after"] = state()
                r["F"][case] = st

    shutil.rmtree(profile, ignore_errors=True)
    return r


def flow_starts(starts):
    return [s for s in starts if s[1] == "flow"]


def test_flow_plays_once_when_first_seen(flow_motion):
    r = flow_motion
    assert r["A_idle"]["motion"] == "idle" and r["A_idle"]["flowStarts"] == 0 and not r["A_idle"]["playing"]
    assert r["A_playing"] is True and r["A_done"] is True
    played = flow_starts(r["A_starts"])
    assert sorted(s[0] for s in played) == sorted(FLOW_SEQUENCE["desktop"]), played
    # Each element's animation started exactly once (no element replays within the pass either).
    assert len({(s[0], s[2], s[3]) for s in played}) == len(played), played
    after = r["A_after"]
    assert after["motion"] == "done" and not after["playing"] and after["running"] == 0, after
    assert after["wires"] == 6 and after["overflow"] == 0, after
    # Nothing else on the page animated, and every animation that ran had one iteration.
    assert [s for s in r["A_final_starts"] if s[1] != "flow"] == [], r["A_final_starts"]
    for sample in r["A_samples"]:
        name, who, iterations = sample.split("|")
        assert who == "flow" and iterations == "1", sample


def test_flow_does_not_replay_after_scrolling_resizing_or_changing_motion_preference(flow_motion):
    r = flow_motion
    once = len(FLOW_SEQUENCE["desktop"])
    for label, st in [("scrolled back", r["A_scrolled"]), *[(f"resized to {w}", st) for w, st in r["A_resized"]],
                      ("reduced motion on", r["A_reduced"]), ("reduced motion off", r["A_unreduced"])]:
        assert st["flowStarts"] == once and st["motion"] == "done" and not st["playing"] and st["running"] == 0, (label, st)
        assert st["overflow"] == 0, (label, st)
    # The layout follows the width on both sides of the breakpoint: connectors from 1181 px, the spine below.
    for width, st in r["A_resized"]:
        wide = width >= 1181
        assert (st["wires"], st["spine"]) == ((6, "none") if wide else (0, "block")), (width, st)
    assert len(r["A_final_starts"]) == once


def test_flow_cancelled_mid_sequence_never_restarts(flow_motion):
    r = flow_motion
    for case, query in (("B", "(min-width: 1181px)"), ("C", "(prefers-reduced-motion: reduce)")):
        assert r[f"{case}_playing"] is True, case
        # The page's own record of the moment the layout (B) or the motion preference (C) changed mid-sequence.
        changed = [t for q, _, t in r[f"{case}_changes"] if q == query]
        assert changed, (case, r[f"{case}_changes"])
        played = flow_starts(r[f"{case}_starts"])
        assert played and played[0][4] < changed[0], (case, played, changed)
        assert len(played) < len(FLOW_SEQUENCE["desktop"]), (case, played)
        # The pass ended once, because of that change: not before the test asked for it (it was still playing then),
        # and promptly. With reduced motion the stylesheet can cancel the animations, and so end the pass, a moment
        # before the page delivers the change event; either way the end lies between the request and that event's
        # first half second.
        ends = r[f"{case}_ends"]
        assert len(ends) == 1, (case, ends)
        end = ends[0]
        assert r[f"{case}_asked"] <= end["at"] < changed[0] + 500, (case, r[f"{case}_asked"], changed, end)
        # Once the end reached the styles, no flow animation was running, and nothing of the sequence -- of either
        # layout -- started again: no start after that point, and no element of the flow ever started twice.
        assert end["running"] == 0, (case, end)
        assert [s for s in played if s[4] > end["settled"]] == [], (case, played, end)
        assert end["starts"] == len(played), (case, end, played)
        assert len({(s[0], s[2], s[3]) for s in played}) == len(played), (case, played)
    for label in ("B_cancelled", "B_later", "B_back", "C_cancelled", "C_later"):
        st = r[label]
        assert st["motion"] == "done" and not st["playing"] and st["running"] == 0, (label, st)
        assert st["flowStarts"] == r[f"{label[0]}_ends"][0]["starts"], (label, st)
    assert r["B_back"]["wires"] == 6 and r["B_back"]["flowStarts"] == len(flow_starts(r["B_starts"]))


def test_flow_startup_change_ends_the_pass_before_it_plays(flow_motion):
    for case, st in flow_motion["F"].items():
        gap = st["gap"]
        # The change really fell in the gap: after the section was seen and read, before React rendered the pass.
        assert gap and gap["motion"] == "idle", (case, gap)
        assert st["motion"] == "done" and not st["playing"] and st["running"] == 0 and st["flowStarts"] == 0, (case, st)
        after = st["after"]
        assert after["motion"] == "done" and not after["playing"] and after["flowStarts"] == 0, (case, after)


def test_flow_never_plays_when_reduced_motion_is_on_when_first_seen(flow_motion):
    r = flow_motion
    for label in ("D_seen", "D_after"):
        st = r[label]
        assert st["motion"] == "done" and st["flowStarts"] == 0 and not st["playing"] and st["running"] == 0, (label, st)


def test_phone_plays_the_vertical_pass_once_and_the_menu_keeps_its_entrance(flow_motion):
    r = flow_motion
    assert r["E_playing"] is True and r["E_done"] is True
    played = flow_starts(r["E_starts"])
    assert sorted(s[0] for s in played) == sorted(FLOW_SEQUENCE["vertical"]), played
    after = r["E_after"]
    assert after["wires"] == 0 and after["spine"] == "block" and after["overflow"] == 0, after
    assert r["E_crossed"]["flowStarts"] == len(played) and r["E_crossed"]["motion"] == "done", r["E_crossed"]
    assert [m[0] for m in r["E_menu"]] == ["k-menu-in"], r["E_menu"]
    assert r["E_final"]["flowStarts"] == len(played)
    # Every animation the phone ran -- the vertical pass and the menu's entrance -- had one computed iteration.
    owners = set()
    for sample in r["E_samples"]:
        name, who, iterations = sample.split("|")
        owners.add(who)
        assert who in ("flow", "menu") and iterations == "1", sample
    assert owners == {"flow", "menu"}, r["E_samples"]


# ---- How it works at the breakpoint, at real browser zoom and on phones; keyboard to its Privacy Policy link -------
# Real page zoom (no emulation) gives fractional CSS widths: a viewport 1299 window px wide at 110% is 1180.9 CSS px,
# where the former max-width: 1180px / min-width: 1181px pair matched neither layout; 1300 px is 1181.8. 200% at 1410
# px is the accessibility zoom, with the sticky header present. A zoom case gives the viewport's width in window pixels
# (its name keeps the 1329/1330/1440 px Windows window it was first measured in, whose frame took 30 px); the window
# is sized to it by measurement (fit_viewport), because the frame a window keeps differs by platform (Linux: 8 px). The Privacy Policy link is reached with the keyboard from the
# section (a click on its heading sets the focus start point), and must show its ring, uncovered by the header.
FLOW_ZOOM_VIEWPORTS = {
    # name: (size, phone, real zoom percent or None)
    "320x640": ((320, 640), True, None),
    "390x844": ((390, 844), True, None),
    "1180x800": ((1180, 800), False, None),
    "1181x800": ((1181, 800), False, None),
    "1440x900": ((1440, 900), False, None),
    "1920x1080": ((1920, 1080), False, None),
    "window-1329-zoom110": ((1299, 900), False, 110),
    "window-1330-zoom110": ((1300, 900), False, 110),
    "window-1440-zoom200": ((1410, 900), False, 200),
}
FLOW_LAYOUT = r"""
const f = document.querySelector('[data-testid="how-flow"]'), rect = e => e.getBoundingClientRect();
const width = document.documentElement.getBoundingClientRect().width;
const outside = [...document.querySelectorAll('#how-it-works *')].filter(e => { const b = rect(e);
  return b.width > 0 && (b.left < -1 || b.right > width + 1) && !e.closest('.m-flow-lid h3'); })
  .map(e => e.getAttribute('class') || e.nodeName).slice(0, 5);
const box = n => { const b = rect(f.querySelector(`[data-flow-card="${n}"]`)); return [b.left, b.top, b.right, b.bottom]; };
const deliver = f.querySelector('.m-wire-deliver');
const at = (p, t) => { const q = p.getPointAtLength(t * p.getTotalLength()), m = p.getScreenCTM(); return [q.x * m.a + m.e, q.y * m.d + m.f]; };
return { width, innerWidth, dpr: devicePixelRatio, outer: [outerWidth, outerHeight],
  wideQuery: matchMedia('(min-width: 1181px)').matches, formerNarrowQuery: matchMedia('(max-width: 1180px)').matches,
  stageDisplay: getComputedStyle(f.querySelector('.m-flow-stage')).display,
  spine: getComputedStyle(f.querySelector('.m-flow-spine')).display,
  stepsBackground: getComputedStyle(f.querySelector('.m-flow-steps')).backgroundImage !== 'none',
  wires: [...f.querySelectorAll('.m-flow-base path')].map(p => [p.getAttribute('class'), Math.round(p.getTotalLength())]),
  deliver: deliver ? [at(deliver, 0), at(deliver, 1)] : null,
  boxes: { prompt: box('prompt'), kalillac: box('kalillac'), openai: box('openai'), response: box('response'), research: box('research') },
  introRight: rect(f.querySelector('.m-flow-intro')).right,
  branch: [...f.querySelectorAll('.m-wire-out, .m-wire-back')].map(p => [at(p, 0), at(p, 1)]),
  overflow: document.documentElement.scrollWidth - document.documentElement.clientWidth, outside };
"""
FLOW_PRIVACY_FOCUS = r"""
const link = document.querySelector('[data-testid="link-how-privacy"]'), a = document.activeElement;
const b = link.getBoundingClientRect(), s = getComputedStyle(link), header = document.querySelector('.site-header');
const h = header.getBoundingClientRect(), top = document.elementFromPoint(b.left + b.width / 2, b.top + b.height / 2);
return { focused: a === link, focusVisible: link.matches(':focus-visible'), outline: [s.outlineStyle, parseFloat(s.outlineWidth), s.outlineColor],
  rect: [b.left, b.top, b.right, b.bottom], innerWidth, innerHeight, header: [h.top, h.bottom], headerPosition: getComputedStyle(header).position,
  uncovered: !!top && (top === link || link.contains(top)) };
"""


def fit_viewport(devtools, session, page, width: int):
    """Size the browser window so the page's viewport is exactly `width` window pixels wide (CSS width x zoom). The
    window's own frame is measured from the page, never assumed, so the same case gives the same CSS width on every
    platform."""
    target = devtools.call("Target.getTargetInfo", {}, session)["targetInfo"]["targetId"]
    window = devtools.call("Browser.getWindowForTarget", {"targetId": target})["windowId"]
    seen = None
    for _ in range(4):
        seen = page.eval("return document.documentElement.getBoundingClientRect().width * devicePixelRatio;")
        if abs(seen - width) < 0.5:
            return
        bounds = devtools.call("Browser.getWindowBounds", {"windowId": window})["bounds"]
        devtools.call("Browser.setWindowBounds",
                      {"windowId": window, "bounds": {"width": round(bounds["width"] + width - seen)}})
        for _ in range(40):
            time.sleep(0.05)
            if page.eval("return document.documentElement.getBoundingClientRect().width * devicePixelRatio;") != seen:
                break
    raise AssertionError(f"the viewport could not be sized to {width} window px (last {seen})")


@pytest.fixture(scope="module", params=list(FLOW_ZOOM_VIEWPORTS))
def flow_view(request, tmp_path_factory):
    browser = require_browser_and_build()
    size, phone, zoom = FLOW_ZOOM_VIEWPORTS[request.param]
    profile = tmp_path_factory.mktemp(f"edge-flow-{request.param}")
    site = Site()
    site.marks = LAUNCH
    r: dict = {"name": request.param, "zoom": zoom}

    with site.http:
        with browser_page(browser, profile, size, phone, reduced_motion=True, zoom_percent=zoom) as (devtools, session):
            page = Page(devtools, session)
            devtools.call("Page.navigate", {"url": site.http.origin + "/"}, session)
            time.sleep(0.5)
            for _ in range(200):
                try:
                    if page.eval("return !!document.querySelector('[data-testid=\"how-flow\"]');"):
                        break
                except AssertionError:
                    pass
                time.sleep(0.05)
            if zoom:
                fit_viewport(devtools, session, page, size[0])
            page.eval("document.getElementById('how-it-works').scrollIntoView({ block: 'start' }); "
                      "await new Promise(r => setTimeout(r, 500)); return true;")
            r["layout"] = page.eval(FLOW_LAYOUT)
            # Keyboard: start from the section's heading, then Tab to the Privacy Policy link.
            spot = page.eval("""const h = document.getElementById('how-heading');
              h.scrollIntoView({ block: 'center' }); await new Promise(r => setTimeout(r, 200));
              const b = h.getBoundingClientRect(); return [b.left + 4, b.top + b.height / 2];""")
            page.click(*spot)
            r["tabs"] = 0
            for _ in range(6):
                press(page, "Tab", "Tab", 9)
                r["tabs"] += 1
                time.sleep(0.15)
                if page.eval("return document.activeElement?.getAttribute('data-testid') === 'link-how-privacy';"):
                    break
            time.sleep(0.3)
            r["privacy"] = page.eval(FLOW_PRIVACY_FOCUS)

    shutil.rmtree(profile, ignore_errors=True)
    return r


def test_flow_layout_is_continuous_across_the_breakpoint(flow_view):
    v, name = flow_view["layout"], flow_view["name"]
    if flow_view["zoom"]:
        # Real zoom at the case's viewport: its width in window pixels, whatever the platform's window frame.
        assert abs(v["width"] * v["dpr"] - FLOW_ZOOM_VIEWPORTS[name][0][0]) < 0.5, v
        assert abs(v["dpr"] - flow_view["zoom"] / 100) < 0.01, v
    if name == "window-1329-zoom110":
        # The width the former pair of queries left without a layout: neither of them matches here.
        assert 1180 < v["width"] < 1181 and not v["wideQuery"] and not v["formerNarrowQuery"], v
    if name == "window-1330-zoom110":
        assert 1181 < v["width"] < 1182 and v["wideQuery"], v
    wide = v["width"] >= 1181
    assert v["wideQuery"] == wide, v
    if wide:
        assert v["stageDisplay"] == "grid" and v["spine"] == "none" and not v["stepsBackground"], v
        assert [c for c, _ in v["wires"]] == ["m-wire m-wire-send", "m-wire m-wire-ask", "m-wire m-wire-answer",
                                             "m-wire m-wire-deliver", "m-wire m-wire-branch m-wire-out",
                                             "m-wire m-wire-branch m-wire-back"] and all(n > 10 for _, n in v["wires"]), v
        (sx, sy), (ex, ey) = v["deliver"]
        kl, kt, kr, kb = v["boxes"]["kalillac"]
        rl, rt, rr, rb = v["boxes"]["response"]
        ol, ot, orr, ob = v["boxes"]["openai"]
        assert kl < sx < kr and sy >= kb - 1 and rl < ex < rr and rb - 1 <= ey <= rb + 24, v
        assert not (ol - 1 <= sx <= orr + 1)
        # The research card stands about 8 px clear of the heading's cut-out (owner, 2026-12-04), and both of its
        # connectors still run straight between Kalillac and the card's lower edge, under the card.
        sl, st, sr, sb = v["boxes"]["research"]
        assert 7 <= sl - v["introRight"] <= 9, (sl, v["introRight"])
        assert len(v["branch"]) == 2, v["branch"]
        for (ax, ay), (bx, by) in v["branch"]:
            assert abs(ax - bx) < .5 and sl < ax < sr and kl < ax < kr, v["branch"]
            assert min(ay, by) >= sb - 1 and min(ay, by) <= sb + 12 and max(ay, by) <= kt + 1, (v["branch"], sb, kt)
    else:
        assert v["stageDisplay"] == "block" and v["spine"] == "block" and v["stepsBackground"] and v["wires"] == [], v
    assert v["overflow"] == 0 and v["outside"] == [], v


def test_flow_privacy_link_is_reached_by_keyboard_with_a_visible_uncovered_ring(flow_view):
    p = flow_view["privacy"]
    assert p["focused"] and p["focusVisible"], (flow_view["tabs"], p)
    assert p["outline"][0] != "none" and p["outline"][1] >= 2 and p["outline"][2] == "rgb(255, 255, 255)", p
    left, top, right, bottom = p["rect"]
    assert left >= 0 and right <= p["innerWidth"] + 1 and bottom <= p["innerHeight"] + 1, p
    if p["headerPosition"] in ("sticky", "fixed"):
        assert top >= p["header"][1] - 1, p                     # not under the sticky header
    assert p["uncovered"], p



def test_sample_documents_on_the_page_are_the_published_files():
    """Each sample the homepage offers is published byte for byte as the manifest records it, with its previews."""
    import hashlib
    manifest = (SITE / "src" / "home" / "sample-manifest.ts").read_text(encoding="utf-8")
    entries = re.findall(r"href: '(/samples/[^']+)', bytes: (\d+),.*?sha256: '([0-9a-f]{64})',", manifest, re.S)
    assert len(entries) == 4, entries
    for href, size, digest in entries:
        data = (SITE / "public" / href.lstrip("/")).read_bytes()
        assert len(data) == int(size) and hashlib.sha256(data).hexdigest() == digest, href
    for src in re.findall(r"src: '(/samples/previews/[^']+)'", manifest):
        assert (SITE / "public" / src.lstrip("/")).is_file(), src
    published = {p.relative_to(SITE / "public").as_posix() for p in (SITE / "public" / "samples").rglob("*") if p.is_file()}
    referenced = {href.lstrip("/") for href, _, _ in entries} | {src.lstrip("/") for src in re.findall(r"src: '(/samples/[^']+)'", manifest)}
    assert published == referenced, published ^ referenced


def test_css_keeps_the_header_sticky_and_decorations_inert():
    css = SITE_CSS.read_text(encoding="utf-8")

    assert re.search(r"\.site-shell \{[^}]*overflow-x: hidden; overflow-x: clip;", css)
    app = APP_TSX.read_text(encoding="utf-8")
    for ornament in ("orbital-wrap", "orbital-glow", "hero-signal-line", "phone-stage", "tool-art"):
        assert ornament not in css and ornament not in app, ornament
    assert ":focus-visible { outline:" in css


def git_diff_names(*paths: str) -> list[str] | None:
    git = shutil.which("git")
    if not git:
        return None
    known = subprocess.run([git, "cat-file", "-e", SLICE_BASE + "^{commit}"], cwd=REPO, capture_output=True)
    if known.returncode != 0:
        return None
    changed = subprocess.run([git, "diff", "--name-only", SLICE_BASE, "--", *paths], cwd=REPO,
                             capture_output=True, text=True, check=True).stdout.split()
    untracked = subprocess.run([git, "ls-files", "--others", "--exclude-standard", "--", *paths], cwd=REPO,
                               capture_output=True, text=True, check=True).stdout.split()
    return changed + untracked


def test_app_frontend_and_site_dependencies_are_untouched():
    # /app/ may differ only in the composer CSS, the composer JavaScript and
    # their cache-busting references -- nothing else under frontend/.
    frontend = git_diff_names("frontend")
    if frontend is None:
        pytest.skip(f"git or the slice base commit {SLICE_BASE} is unavailable")
    # Plus exactly the two vendored highlight.js files for code highlighting
    # (pinned by hash in test_frontend_error_contract.py).
    # Phase 4C.1 adds one file: the appearance script (test_homepage_handoff checks all it may do).
    assert set(frontend) <= {"frontend/app.css", "frontend/app.js", "frontend/index.html", "frontend/appearance.js",
                             "frontend/vendor/highlight/highlight.min.js",
                             "frontend/vendor/highlight/LICENSE"}, frontend

    names = git_diff_names(
        "site/package.json", "site/package-lock.json", "site/vite.config.ts", "site/index.html",
        "site/deployment-preserve-live-assets.txt", "site/public",
    )
    if names is None:
        pytest.skip(f"git or the slice base commit {SLICE_BASE} is unavailable")
    # The domain migration deliberately changes only these build-boundary
    # files. Verify their complete contents against the old baseline plus
    # the exact reviewed edits, rather than relaxing the dependency guard.
    approved = {
        "site/vite.config.ts", "site/index.html",
        "site/deployment-preserve-live-assets.txt",
    }
    # Phase 4B adds static files only, no dependency or build change: the reversed logo for the navy header and the
    # sample documents with their previews (each verified by test_sample_documents_on_the_page_are_the_published_files).
    # Phase 4C.1 adds the first-frame appearance script (and its one <script> line in index.html, below).
    added = {n for n in names if n.startswith("site/public/samples/")
             or n in ("site/public/assets/kalillac-ai-logo-reversed.png", "site/public/appearance-init.js")}
    assert "site/public/appearance-init.js" in added
    assert "site/public/assets/kalillac-ai-logo-reversed.png" in added
    names = [n for n in names if n not in added]
    assert set(names) == approved, names
    for name in approved:
        baseline = subprocess.check_output(
            [shutil.which("git"), "show", f"{SLICE_BASE}:{name}"], cwd=REPO,
        ).decode("utf-8")
        if name.endswith("vite.config.ts"):
            expected = baseline.replace(
                "import { defineConfig } from 'vite';",
                "import { defineConfig } from 'vite';\nimport { publicMetadata } from './public-metadata';",
            ).replace(
                "plugins: [react(), tailwindcss()],",
                "plugins: [react(), tailwindcss(), publicMetadata()],",
            ).replace(
                "// at /app/ and embedded here as a same-origin iframe.",
                "// at /app/. The homepage never loads it; its Send opens it.",
            )
        elif name.endswith("index.html"):
            expected = baseline.replace(
                '    <meta property="og:type" content="website" />',
                '    <meta property="og:type" content="website" />\n'
                '    <link rel="canonical" href="https://kalillac.ai/" />\n'
                '    <meta property="og:url" content="https://kalillac.ai/" />\n'
                '    <meta property="og:image" content="https://kalillac.ai/assets/kalillac-ai-logo.png" />\n'
                '    <meta property="og:image:alt" content="Kalillac AI" />',
            ).replace(
                '    <meta name="twitter:card" content="summary_large_image" />',
                '    <meta name="twitter:card" content="summary_large_image" />\n'
                '    <meta name="twitter:image" content="https://kalillac.ai/assets/kalillac-ai-logo.png" />\n'
                '    <meta name="twitter:image:alt" content="Kalillac AI" />',
            ).replace(
                '    <link rel="icon" href="/favicon.ico" />',
                '    <link rel="icon" href="/favicon.ico" />\n    <script src="/appearance-init.js"></script>',
            )
        else:
            expected = baseline.replace("/robots.txt\n", "").replace("/sitemap.xml\n", "")
        assert (REPO / name).read_text(encoding="utf-8") == expected, name

    package = json.loads((SITE / "package.json").read_text(encoding="utf-8"))
    assert set(package["dependencies"]) == {"lucide-react", "react", "react-dom", "wouter"}


# ---- focus indicators on the homepage's navy and light surfaces (Phase 4B corrections) --------------------------
# Codex found the light ring (#8cc0ff, 1.6-1.9:1) on the white sample sheet and in the preview dialog, and preview
# rings clipped by their card. Every author-defined ring is checked where it is drawn: its colour for the surface it
# is on, nothing that clips it, and each ring colour's contrast against every colour of the surfaces it is used on.

FOCUS_RECORDER = r"""
const DARK = '.site-header-inner, .hero, .m-premium-copy, .m-trust-panel, .m-flow-stage, .m-closing-panel, .m-plan-premium';
const LIGHT_INSIDE_DARK = '.m-gallery, .m-dialog, .mobile-site-menu';
const surface = el => (el.closest(LIGHT_INSIDE_DARK) ? 'light' : el.closest(DARK) ? 'dark' : 'light');
const clippedBy = el => { const s = getComputedStyle(el), b = el.getBoundingClientRect();
  const grow = parseFloat(s.outlineOffset) + parseFloat(s.outlineWidth);
  const ring = {left: b.left - grow, top: b.top - grow, right: b.right + grow, bottom: b.bottom + grow};
  const out = [];
  for (let a = el.parentElement; a && a !== document.documentElement; a = a.parentElement) {
    const as = getComputedStyle(a);
    if (as.overflowX === 'visible' && as.overflowY === 'visible') continue;
    if (a === document.body || a.classList.contains('site-shell')) continue;   // page-level clip only (no scroll)
    const r = a.getBoundingClientRect();
    if (ring.left < r.left - 0.5 || ring.right > r.right + 0.5 || ring.top < r.top - 0.5 || ring.bottom > r.bottom + 0.5)
      out.push(typeof a.className === 'string' ? a.className : a.tagName);
  }
  return out; };
window.__fw = { stops: [], record(where) { const el = document.activeElement;
  if (!el || el === document.body) return false; const s = getComputedStyle(el);
  this.stops.push({ where, testid: el.getAttribute('data-testid'), tag: el.tagName,
    name: (el.getAttribute('aria-label') || el.textContent || '').trim().slice(0, 40), surface: surface(el),
    color: s.outlineColor, style: s.outlineStyle, width: parseFloat(s.outlineWidth), offset: parseFloat(s.outlineOffset),
    shellFocus: !!el.closest('.hc-shell'), clipped: clippedBy(el) });
  return true; } };
return true;
"""


@pytest.fixture(scope="module")
def focus_walk(tmp_path_factory):
    browser = require_browser_and_build()
    profile = tmp_path_factory.mktemp("edge-focus-walk")
    site = Site()
    site.marks = ("accounts", "files")
    with site.http:
        with browser_page(browser, profile, VIEWPORTS["desktop"], False) as (devtools, session):
            page = Page(devtools, session)
            devtools.call("Page.navigate", {"url": site.http.origin + "/"}, session)
            time.sleep(0.5)
            page.eval("for (let i = 0; i < 400 && !document.getElementById('home-composer-input'); i++)"
                      " await new Promise(r => setTimeout(r, 25)); await new Promise(r => setTimeout(r, 600)); return true;")
            page.eval(FOCUS_RECORDER)
            # Real Tab presses through the whole page, from the top.
            for _ in range(70):
                press(page, "Tab", "Tab", 9)
                time.sleep(0.04)
                page.eval("return window.__fw.record('page');")
            # The preview dialog: opened from its button with the keyboard, then every control in it.
            page.eval("document.querySelector('[data-testid=\"sample-preview-word\"]').focus(); return true;")
            press(page, "Enter", "Enter", 13, text="\r")
            time.sleep(0.6)
            page.eval("return window.__fw.record('dialog-open');")
            for _ in range(14):
                press(page, "Tab", "Tab", 9)
                time.sleep(0.04)
                page.eval("return window.__fw.record('dialog');")
            press(page, "Escape", "Escape", 27)
            time.sleep(0.4)
            returned = page.eval("return document.activeElement.getAttribute('data-testid');")
            dialog_open = page.eval("return document.querySelector('.m-dialog').open;")
            stops = page.eval("return window.__fw.stops;")
    shutil.rmtree(profile, ignore_errors=True)
    return {"stops": stops, "returned": returned, "dialogOpen": dialog_open}


WHITE_RING, BLUE_RING = "rgb(255, 255, 255)", "rgb(0, 77, 204)"


def test_every_focus_ring_has_the_colour_for_its_surface_and_is_not_clipped(focus_walk):
    stops = [s for s in focus_walk["stops"] if not s["shellFocus"]]    # The message box shows focus on its frame.
    assert len(stops) > 30 and any(s["where"] == "dialog" for s in stops)
    for stop in stops:
        assert stop["style"] == "solid" and stop["width"] >= 2, stop
        assert stop["color"] == (WHITE_RING if stop["surface"] == "dark" else BLUE_RING), stop
        assert stop["clipped"] == [], stop
    # The surfaces Codex named are covered: the gallery's preview buttons and downloads, and the dialog's controls.
    seen = {s["testid"] for s in stops}
    for testid in ("sample-preview-word", "sample-download-pdf", "sample-dialog-close", "sample-dialog-download",
                   "button-start-session", "link-home-premium", "link-full-privacy", "link-closing-chat"):
        assert testid in seen, testid
    assert all(s["surface"] == "light" for s in stops if s["where"].startswith("dialog"))


def test_the_preview_dialog_returns_focus_to_its_button(focus_walk):
    assert focus_walk["dialogOpen"] is False and focus_walk["returned"] == "sample-preview-word"


def contrast(a: str, b: str) -> float:
    def lum(hexcolor):
        rgb = f"rgb({int(hexcolor[1:3], 16)}, {int(hexcolor[3:5], 16)}, {int(hexcolor[5:7], 16)})"
        return luminance(rgb)
    high, low = sorted((lum(a), lum(b)), reverse=True)
    return (high + 0.05) / (low + 0.05)


# The colours each ring can sit next to: the surfaces' flat colours and gradient stops, and for the navy panels the
# lightest point under their blue light (the colours of site/src/index.css's marketing layer).
DARK_SURFACES = ("#050d2c", "#040a20", "#071538", "#0a2263", "#0e45b1", "#050d2c", "#0a1c52", "#0e2a78", "#0844b1",
                 "#073589", "#0a2a8f", "#0b46d6", "#0069ff",
                 # Owner-approved references 2026-12-03: the Premium and privacy panels and the navy Premium card.
                 "#040b26", "#08184a", "#0b2266", "#081a4e", "#061133", "#0a1a4a",
                 # How it works route panel (2026-12-04): the narrow layout's panel top.
                 "#071a4f")
LIGHT_SURFACES = ("#ffffff", "#f4f7fc", "#f8fafd", "#f1f5fb", "#e6edf7", "#eef2f9", "#e4ebf6", "#f3f6fb", "#eef4ff",
                  "#f2f7ff",
                  # The free card, the example cards and the How it works band (2026-12-03).
                  "#f5f9ff", "#edf3ff", "#f2f5fa", "#edf2fa", "#e7eff9")


def test_ring_colours_have_at_least_3_to_1_against_every_surface_they_are_used_on():
    css = SITE_CSS.read_text(encoding="utf-8")
    assert ".home-shell .m-closing-panel :focus-visible { outline-color: #ffffff; }" in css
    assert ".site-shell :focus-visible { outline: 3px solid #004dcc; outline-offset: 4px; }" in css
    assert "#8cc0ff; }" not in css.split("Focus rings (Phase 4B corrections)")[1].split("[data-account-pending]")[0]
    assert ".home-shell .m-sample-preview:focus-visible { outline-offset: -5px; }" in css
    worst_dark = min(contrast("#ffffff", c) for c in DARK_SURFACES)
    worst_light = min(contrast("#004dcc", c) for c in LIGHT_SURFACES)
    assert worst_dark >= 4.5 and worst_light >= 3, (worst_dark, worst_light)


# ---- End & erase: discoverable and operable everywhere the chat appears --------------------------
# The control's label is visible text (never only a tooltip or a screen-reader
# label) in the /app/ workspace, down to a 360 x 640 phone, by keyboard and by
# touch, with and without reduced motion.
# Nothing is erased here: every path ends at Cancel or Escape, and nothing is
# sent.

ERASE_STATE = r"""const c = window.__cx, b = c.el('erase-btn'), label = b.querySelector('.erase-btn-label');
  const cs = c.win().getComputedStyle(b), ls = c.win().getComputedStyle(label), dialog = c.el('erase-dialog');
  return { button: c.abs(b), label: c.abs(label), shell: c.abs(c.el('composer-shell')),
    input: c.abs(c.el('composer-input')), send: c.abs(c.el('send-btn')),
    labelText: label.textContent, labelDisplay: ls.display, labelVisibility: ls.visibility,
    labelOpacity: ls.opacity, labelClip: ls.clip, labelClipPath: ls.clipPath,
    labelFontSize: parseFloat(ls.fontSize), labelTruncated: label.scrollWidth > label.clientWidth + 1,
    disabled: b.disabled, transition: cs.transitionDuration,
    focusIsButton: c.doc().activeElement === b, focusVisible: b.matches(':focus-visible'),
    outlineStyle: cs.outlineStyle,
    dialogOpen: dialog.open, focusIsCancel: c.doc().activeElement === c.el('erase-dialog-cancel'),
    cancel: dialog.open ? c.abs(c.el('erase-dialog-cancel')) : null,
    embedded: c.doc().body.classList.contains('is-embedded'),
    innerWidth, innerHeight, docScrollWidth: document.documentElement.scrollWidth,
    childInnerWidth: c.win().innerWidth, childScrollWidth: c.doc().documentElement.scrollWidth,
    ...c.state() };"""

ERASE_VIEWPORTS = {
    # name: (page, size, phone, reduced motion)
    "direct-desktop": ("/app/", VIEWPORTS["desktop"], False, False),
    "direct-mobile-reduced-motion": ("/app/", VIEWPORTS["mobile"], True, True),
    "direct-360x640": ("/app/", (360, 640), True, False),
    "direct-desktop-reduced-motion": ("/app/", VIEWPORTS["desktop"], False, True),
}


def key(page: Page, name: str, code: str, vk: int, modifiers: int = 0):
    """A real (trusted) key press, delivered to whatever has focus."""
    for kind in ("rawKeyDown", "keyUp"):
        page.dt.call("Input.dispatchKeyEvent", {"type": kind, "key": name, "code": code,
                                                "windowsVirtualKeyCode": vk, "modifiers": modifiers},
                     page.session)


def run_erase_scenario(page: Page) -> dict:
    r: dict = {}
    page.eval(COMPOSER_HELPERS)
    page.eval("""for (let i = 0; i < 400 && !(window.__cx.doc() && window.__cx.el('composer-input')); i++)
        await window.__cx.wait(25);
      await window.__cx.wait(300); return true;""")

    def state():
        return page.eval(ERASE_STATE)

    r["idle"] = state()
    page.eval("""window.__cx.setValue('a draft to keep');
      window.__cx.el('erase-btn').scrollIntoView({block: 'center'});
      await window.__cx.wait(900); return true;""")
    r["draft"] = state()

    # Keyboard only: from the message field, Shift+Tab reaches End & erase,
    # Enter opens the dialog with Cancel focused, Escape closes it.
    page.eval("window.__cx.el('composer-input').focus(); await window.__cx.wait(100); return true;")
    key(page, "Tab", "Tab", 9, modifiers=8)
    time.sleep(0.2)
    r["tabbed"] = state()
    press(page, "Enter", "Enter", 13, text="\r")
    time.sleep(0.3)
    r["keyboardOpen"] = state()
    key(page, "Escape", "Escape", 27)
    time.sleep(0.3)
    r["keyboardClosed"] = state()

    # Touch or mouse: a real press on the visible control, then on Cancel.
    button = r["keyboardClosed"]["button"]
    page.click(button["left"] + button["width"] / 2, button["top"] + button["height"] / 2)
    time.sleep(0.3)
    r["pressOpen"] = state()
    cancel = r["pressOpen"]["cancel"]
    if cancel:
        page.click(cancel["left"] + cancel["width"] / 2, cancel["top"] + cancel["height"] / 2)
        time.sleep(0.3)
    r["pressClosed"] = state()
    return r


@pytest.fixture(scope="module", params=list(ERASE_VIEWPORTS))
def erase_control(request, tmp_path_factory):
    browser = require_browser_and_build()
    path, size, phone, reduced = ERASE_VIEWPORTS[request.param]
    profile = tmp_path_factory.mktemp(f"edge-erase-{request.param}")
    site = Site()
    site.child_passive = path == "/app/"

    with site.http:
        with browser_page(browser, profile, size, phone, reduced_motion=reduced) as (devtools, session):
            page = Page(devtools, session)
            devtools.call("Page.navigate", {"url": site.http.origin + path}, session)
            time.sleep(0.5)
            result = run_erase_scenario(page)

    shutil.rmtree(profile, ignore_errors=True)
    result.update(name=request.param, path=path, size=size, reduced=reduced)
    return result


def inside(inner: dict, outer: dict, slack: float = 0.5) -> bool:
    return (inner["left"] >= outer["left"] - slack and inner["right"] <= outer["right"] + slack
            and inner["top"] >= outer["top"] - slack and inner["bottom"] <= outer["bottom"] + slack)


def intersects(a: dict, b: dict, slack: float = 0.5) -> bool:
    """The two boxes share some area (edges that merely touch do not count)."""
    return (min(a["right"], b["right"]) - max(a["left"], b["left"]) > slack
            and min(a["bottom"], b["bottom"]) - max(a["top"], b["top"]) > slack)


def test_erase_label_is_visible_text_that_fits_beside_the_composer(erase_control):
    s = erase_control["draft"]
    assert s["embedded"] is False and erase_control["path"] == "/app/"
    assert s["labelText"] == "End & erase"
    assert s["labelDisplay"] != "none" and s["labelVisibility"] == "visible"
    assert float(s["labelOpacity"]) == 1 and s["labelClip"] in ("auto", "") and s["labelClipPath"] == "none"
    assert s["labelFontSize"] >= 12 and s["label"]["width"] >= 40 and s["labelTruncated"] is False
    assert inside(s["label"], s["button"]) and inside(s["button"], s["shell"])
    # A comfortable control that never overlaps the message field or Send. In a phone-width frame (the owner-approved
    # /app/ layout, 51a8e0d) End & erase takes its own row above the message field and Send, which share the row
    # below it; otherwise all three share one row.
    assert s["button"]["height"] >= 36
    assert inside(s["send"], s["shell"]) and inside(s["input"], s["shell"])
    for a, b in (("button", "input"), ("button", "send"), ("input", "send")):
        assert not intersects(s[a], s[b]), (a, b, s[a], s[b])
    if s["childInnerWidth"] <= 400:
        assert s["button"]["bottom"] <= s["input"]["top"] and s["button"]["bottom"] <= s["send"]["top"], s
        assert s["input"]["right"] <= s["send"]["left"], (s["input"], s["send"])
        assert s["send"]["top"] < s["input"]["bottom"] and s["input"]["top"] < s["send"]["bottom"], s   # one row
        assert s["input"]["width"] >= s["shell"]["width"] - s["send"]["width"] - 40, s["input"]
    else:
        assert s["button"]["right"] < s["send"]["left"]
        assert s["button"]["right"] <= s["input"]["left"] and s["input"]["right"] <= s["send"]["left"]
        assert s["input"]["width"] >= 200, s["input"]
    assert s["button"]["top"] >= 0 and s["button"]["bottom"] <= s["innerHeight"]   # on screen
    assert s["docScrollWidth"] <= s["innerWidth"] and s["childScrollWidth"] <= s["childInnerWidth"]


def test_erase_is_disabled_only_without_anything_to_erase(erase_control):
    assert erase_control["idle"]["disabled"] is True
    assert erase_control["idle"]["labelText"] == "End & erase"      # still visible while disabled
    assert erase_control["draft"]["disabled"] is False


def test_erase_is_reachable_and_operable_by_keyboard(erase_control):
    tabbed = erase_control["tabbed"]
    assert tabbed["focusIsButton"] is True and tabbed["focusVisible"] is True
    assert tabbed["outlineStyle"] != "none"
    opened = erase_control["keyboardOpen"]
    assert opened["dialogOpen"] is True and opened["focusIsCancel"] is True   # the safe choice first
    closed = erase_control["keyboardClosed"]
    assert closed["dialogOpen"] is False and closed["focusIsButton"] is True
    assert closed["value"] == "a draft to keep"


def test_erase_opens_with_a_real_press_and_cancel_keeps_everything(erase_control):
    opened = erase_control["pressOpen"]
    assert opened["dialogOpen"] is True and opened["focusIsCancel"] is True
    closed = erase_control["pressClosed"]
    assert closed["dialogOpen"] is False and closed["value"] == "a draft to keep"
    assert closed["requests"] == []                                  # nothing was sent


def test_erase_control_follows_the_motion_preference(erase_control):
    duration = erase_control["draft"]["transition"]
    parts = duration.replace(" ", "").split(",")
    if erase_control["reduced"]:
        assert set(parts) == {"0s"}, duration
    else:
        assert any(part != "0s" for part in parts), duration


def test_header_offset_and_cta_landing_share_one_css_token():
    css = SITE_CSS.read_text(encoding="utf-8")
    app = APP_TSX.read_text(encoding="utf-8")
    assert ".site-shell { --k-header-h: calc(72px + env(safe-area-inset-top, 0px)); }" in css
    assert ".site-shell { --k-header-h: calc(64px + env(safe-area-inset-top, 0px)); }" in css
    assert "height: var(--k-header-h); padding-top: env(safe-area-inset-top, 0px);" in css
    assert "scroll-margin-top: calc(var(--k-header-h) + 16px);" in css
    header = css[css.index(".site-header { position: sticky;"):]
    header = header[: header.index("}")]
    assert "background: #fff;" in header and "backdrop-filter" not in header
    assert "parseFloat(getComputedStyle(slot).scrollMarginTop)" in app


# --- the homepage composer (native, trusted input) --------------------------------------------------

HOME_HELPERS = r"""
window.__hx = {
  wait: ms => new Promise(r => setTimeout(r, ms)),
  input: () => document.getElementById('home-composer-input'),
  shell: () => document.querySelector('.hc-shell'),
  send: () => document.querySelector('[data-testid="button-home-send"]'),
  clear: () => document.querySelector('[data-testid="button-home-clear"]'),
  cards: () => [...document.querySelectorAll('[data-testid="home-card"]')],
  header: () => document.querySelector('.site-header'),
  rect: el => { const b = el.getBoundingClientRect();
    return {left: b.left, top: b.top, right: b.right, bottom: b.bottom, width: b.width, height: b.height}; },
  setValue: v => { const i = window.__hx.input();
    Object.getOwnPropertyDescriptor(HTMLTextAreaElement.prototype, 'value').set.call(i, v);
    i.dispatchEvent(new Event('input', {bubbles: true})); },
  blurAll: () => { if (document.activeElement && document.activeElement !== document.body) document.activeElement.blur(); },
  state: () => { const i = window.__hx.input(), t = s => document.querySelector(s).textContent;
    return { value: i.value, placeholder: i.placeholder, focused: document.activeElement === i, readOnly: i.readOnly,
             invalid: i.getAttribute('aria-invalid'), sendDisabled: window.__hx.send().disabled,
             clearDisabled: window.__hx.clear().disabled, status: t('[data-testid="home-composer-status"]'),
             alert: t('[data-testid="home-composer-alert"]'),
             count: (document.querySelector('[data-testid="home-composer-count"]') || {}).textContent || null,
             path: location.pathname, href: location.href, historyLength: history.length,
             session: Object.keys(sessionStorage), local: localStorage.length, cookie: document.cookie }; },
  sample: async (ms, every) => { const out = [];
    for (let t = 0; t <= ms; t += every) { out.push(Math.round(window.scrollY)); await window.__hx.wait(every); }
    return out; },
};
return true;
"""


def key_press(page: Page, key: str, code: str, vk: int, text: str | None = None, modifiers: int = 0):
    down = {"type": "keyDown", "key": key, "code": code, "windowsVirtualKeyCode": vk, "modifiers": modifiers}
    if text is not None:
        down["text"] = text
    page.dt.call("Input.dispatchKeyEvent", down, page.session)
    page.dt.call("Input.dispatchKeyEvent", {"type": "keyUp", "key": key, "code": code, "windowsVirtualKeyCode": vk,
                                            "modifiers": modifiers}, page.session)


def center(box: dict) -> tuple[float, float]:
    return box["left"] + box["width"] / 2, box["top"] + box["height"] / 2


def run_home_scenario(page: Page, reduced: bool) -> dict:
    r: dict = {"reduced": reduced}
    page.eval(HOME_HELPERS)
    page.eval("for (let i = 0; i < 400 && !window.__hx.input(); i++) await window.__hx.wait(25);"
              "await window.__hx.wait(400); return true;")
    st = lambda: page.eval("return window.__hx.state();")  # noqa: E731

    # ---- landing ----------------------------------------------------------------------------------
    r["landing"] = page.eval("""const hx = window.__hx, i = hx.input();
      const name = el => el.getAttribute('aria-label') || (el.labels && el.labels.length ? el.labels[0].textContent
        : el.textContent.replace(/\\s+/g, ' ').trim());
      return { scrollY, innerWidth, innerHeight,
        docScrollWidth: document.documentElement.scrollWidth, bodyScrollWidth: document.body.scrollWidth,
        header: hx.rect(hx.header()), panel: hx.rect(document.querySelector('[data-testid="home-composer"]')),
        shell: hx.rect(hx.shell()), input: hx.rect(i), send: hx.rect(hx.send()), clear: hx.rect(hx.clear()),
        cta: hx.rect(document.querySelector('[data-testid="button-start-session"]')),
        trustItems: [...document.querySelectorAll('.hero-under-note .trust-item')].map(e =>
          ({...hx.rect(e), fontSize: parseFloat(getComputedStyle(e).fontSize)})),
        cards: hx.cards().map(c => ({ ...hx.rect(c), tag: c.tagName, type: c.type, name: name(c),
          description: document.getElementById(c.getAttribute('aria-describedby')).textContent,
          href: c.getAttribute('href') })),
        labels: [...i.labels].map(l => l.textContent), inputTag: i.tagName, rows: i.rows,
        describedBy: document.getElementById(i.getAttribute('aria-describedby')).textContent,
        sendName: name(hx.send()), sendType: hx.send().type, clearName: name(hx.clear()),
        statusRole: document.querySelector('[data-testid="home-composer-status"]').getAttribute('role'),
        alertRole: document.querySelector('[data-testid="home-composer-alert"]').getAttribute('role'),
        links: [...document.querySelectorAll('[data-testid="home-composer"] a')].length,
        controls: [...document.querySelectorAll('[data-testid="home-composer"] button, [data-testid="home-composer"] input, ' +
                                                '[data-testid="home-composer"] textarea, [data-testid="home-composer"] select')]
          .map(e => e.tagName + ':' + (e.type || '') + ':' + name(e)),
        eyebrow: (() => { const e = document.querySelector('.hero .eyebrow'), s = getComputedStyle(e),
                                 b = getComputedStyle(e, '::before');
          return { text: e.textContent, tag: e.tagName, background: s.backgroundColor, radius: s.borderRadius,
                   ruleContent: b.content, ruleWidth: parseFloat(b.width), ruleHeight: parseFloat(b.height),
                   ruleColor: b.backgroundColor }; })(),
        ...hx.state() };""")

    # ---- pointer, caret and decoration ------------------------------------------------------------
    r["styles"] = page.eval("""const hx = window.__hx, cs = el => getComputedStyle(el);
      const out = { inputCursor: cs(hx.input()).cursor, shellCursor: cs(hx.shell()).cursor,
        caretColor: cs(hx.input()).caretColor, inputColor: cs(hx.input()).color,
        shellBackground: cs(hx.shell()).backgroundColor, sendCursorEmpty: cs(hx.send()).cursor,
        cardCursors: hx.cards().map(c => cs(c).cursor),
        ctaCursor: cs(document.querySelector('[data-testid="button-start-session"]')).cursor,
        decorative: ['.orbital-wrap', '.hero-signal-line', '.phone-stage'].map(s =>
          [s, [...document.querySelectorAll(s)].map(e => cs(e).pointerEvents)]) };
      hx.setValue('draft'); await hx.wait(50);
      out.sendWithDraft = [cs(hx.send()).cursor, hx.send().disabled, cs(hx.clear()).cursor, hx.clear().disabled];
      hx.setValue(''); await hx.wait(50); return out;""")

    # ---- the visible typing area focuses the real field (trusted clicks) ------------------------
    page.eval("""const hx = window.__hx, s = hx.shell().getBoundingClientRect(), h = hx.header().getBoundingClientRect();
      if (s.top < h.bottom || s.bottom > innerHeight) window.scrollTo({top: scrollY + s.top - h.bottom - 24, behavior: 'instant'});
      await hx.wait(150); return true;""")
    box = page.eval("return window.__hx.rect(window.__hx.input());")
    r["typingAreaClicks"] = []
    for fx in (0.05, 0.5, 0.95):
        for fy in (0.25, 0.75):
            page.eval("window.__hx.blurAll(); return true;")
            page.click(box["left"] + box["width"] * fx, box["top"] + box["height"] * fy)
            time.sleep(0.12)
            r["typingAreaClicks"].append(st())

    # ---- typing, a new line, Unicode, editing and Clear draft -------------------------------------
    page.eval("window.__hx.blurAll(); window.__hx.input().focus(); return true;")
    page.dt.call("Input.insertText", {"text": "first line"}, page.session)
    key_press(page, "Enter", "Enter", 13, text="\r", modifiers=8)        # Shift+Enter
    page.dt.call("Input.insertText", {"text": "second \u2713 \U0001F642 \u65e5\u672c\u8a9e"}, page.session)
    time.sleep(0.2)
    r["typed"] = st()
    page.eval("window.__hx.input().select(); return true;")
    page.dt.call("Input.insertText", {"text": "replaced"}, page.session)
    time.sleep(0.2)
    r["edited"] = st()
    page.click(*center(page.eval("return window.__hx.rect(window.__hx.clear());")))
    time.sleep(0.25)
    r["cleared"] = st()

    # ---- nothing empty, blank or too long can be sent --------------------------------------------
    page.eval("window.__hx.setValue('   \\n\\t  '); window.__hx.input().focus(); return true;")
    time.sleep(0.1)
    r["whitespace"] = st()
    key_press(page, "Enter", "Enter", 13, text="\r")
    page.click(*center(page.eval("return window.__hx.rect(window.__hx.send());")))
    time.sleep(0.4)
    r["whitespaceAfterSend"] = st()
    page.eval("window.__hx.setValue('x'.repeat(4001)); return true;")
    time.sleep(0.1)
    r["overLimit"] = st()
    page.eval("window.__hx.setValue('\\u{1F600}'.repeat(4000)); return true;")
    time.sleep(0.1)
    r["atLimitCodePoints"] = st()
    page.eval("window.__hx.setValue(''); return true;")

    # ---- an IME still composing never sends ------------------------------------------------------
    r["ime"] = page.eval("""const hx = window.__hx, i = hx.input();
      hx.setValue('\\u6f22\\u5b57'); i.focus();
      i.dispatchEvent(new CompositionEvent('compositionstart', {bubbles: true}));
      i.dispatchEvent(new KeyboardEvent('keydown', {key: 'Enter', keyCode: 13, bubbles: true, cancelable: true}));
      await hx.wait(150); const during = hx.state();
      i.dispatchEvent(new CompositionEvent('compositionend', {bubbles: true, data: '\\u6f22\\u5b57'}));
      i.dispatchEvent(new KeyboardEvent('keydown', {key: 'Enter', isComposing: true, bubbles: true, cancelable: true}));
      i.dispatchEvent(new KeyboardEvent('keydown', {key: 'Enter', keyCode: 229, bubbles: true, cancelable: true}));
      await hx.wait(150); const after = hx.state(); hx.setValue(''); return { during, after };""")

    # ---- the examples: focus and suggest, never navigate or overwrite ---------------------------
    r["cards"] = []
    for index in range(4):
        page.eval("window.__hx.setValue(''); window.__hx.blurAll(); return true;")
        page.eval(f"window.__hx.cards()[{index}].scrollIntoView({{block: 'center', behavior: 'instant'}}); "
                  "await window.__hx.wait(80); return true;")
        page.click(*center(page.eval(f"return window.__hx.rect(window.__hx.cards()[{index}]);")))
        time.sleep(0.15)
        empty = st()
        page.eval("window.__hx.setValue('keep my draft'); window.__hx.blurAll(); return true;")
        page.click(*center(page.eval(f"return window.__hx.rect(window.__hx.cards()[{index}]);")))
        time.sleep(0.15)
        r["cards"].append({"empty": empty, "draft": st()})
    page.eval("window.__hx.setValue(''); window.__hx.blurAll(); return true;")

    # ---- "Start a private session" from the top, then from the bottom of the page ---------------
    page.eval("window.scrollTo({top: 0, behavior: 'instant'}); await window.__hx.wait(150); return true;")
    page.click(*center(r["landing"]["cta"]))
    r["ctaFromTop"] = page.eval("""const hx = window.__hx, samples = await hx.sample(1500, 50);
      return { samples, header: hx.rect(hx.header()), shell: hx.rect(hx.shell()), innerHeight, ...hx.state() };""")
    r["ctaFromBottom"] = page.eval("""const hx = window.__hx; hx.blurAll();
      window.scrollTo({top: document.documentElement.scrollHeight, behavior: 'instant'}); await hx.wait(150);
      const start = Math.round(scrollY);
      document.querySelector('[data-testid="button-start-session"]').click();
      const samples = await hx.sample(1800, 30);
      return { start, samples, header: hx.rect(hx.header()), shell: hx.rect(hx.shell()), innerHeight, ...hx.state() };""")

    # ---- keyboard: the composer, then the examples, every stop with a visible ring --------------
    # A press on the header's empty edge starts keyboard navigation from the top of the page.
    page.eval("window.__hx.blurAll(); window.scrollTo({top: 0, behavior: 'instant'}); await window.__hx.wait(100); "
              "return true;")
    page.click(2, 2)
    r["tabStops"] = []
    for _ in range(30):
        key_press(page, "Tab", "Tab", 9)
        time.sleep(0.06)
        stop = page.eval("""const e = document.activeElement, s = getComputedStyle(e), b = e.getBoundingClientRect();
          const shell = e.closest('.hc-shell');
          // The box's border settles after its 160 ms transition.
          if (shell) await new Promise(r => setTimeout(r, 300));
          const ss = shell && getComputedStyle(shell);
          return { id: e.id, testid: e.getAttribute('data-testid'), tag: e.tagName,
                   outlineStyle: s.outlineStyle, outlineWidth: parseFloat(s.outlineWidth),
                   shellBorder: ss ? ss.borderTopColor : null, shellRing: ss ? ss.boxShadow : null,
                   onScreen: b.top >= 0 && b.bottom <= innerHeight + 1 };""")
        r["tabStops"].append(stop)
        if stop["testid"] == "home-card" and sum(1 for s in r["tabStops"] if s["testid"] == "home-card") == 4:
            break

    r["final"] = page.eval("return { docScrollWidth: document.documentElement.scrollWidth, innerWidth, "
                           "...window.__hx.state() };")
    return r


@pytest.fixture(scope="module", params=[
    ("desktop", False, ()), ("desktop", True, ()), ("mobile", False, ()), ("mobile", True, ()),
    ("desktop", False, ("accounts", "files")),
], ids=["desktop", "desktop-reduced-motion", "mobile", "mobile-reduced-motion", "desktop-launch"])
def homepage(request, tmp_path_factory):
    browser = require_browser_and_build()
    viewport, reduced, marks = request.param
    profile = tmp_path_factory.mktemp(f"edge-home-{viewport}-{int(reduced)}-{len(marks)}")
    site = Site()
    site.child_passive = True
    site.marks = marks

    with site.http:
        with browser_page(browser, profile, VIEWPORTS[viewport], viewport == "mobile",
                          reduced_motion=reduced) as (devtools, session):
            page = Page(devtools, session)
            devtools.call("Page.navigate", {"url": site.http.origin + "/"}, session)
            time.sleep(0.5)
            result = run_home_scenario(page, reduced)
        result["serverPaths"] = list(site.http.paths)

    shutil.rmtree(profile, ignore_errors=True)
    result["viewport"], result["size"] = viewport, VIEWPORTS[viewport]
    result["accounts"] = "accounts" in marks
    return result


def test_lands_at_the_top_with_the_header_visible_and_no_horizontal_overflow(homepage):
    landing = homepage["landing"]
    assert landing["scrollY"] == 0 and landing["header"]["top"] == 0
    assert landing["docScrollWidth"] <= landing["innerWidth"] and landing["bodyScrollWidth"] <= landing["innerWidth"]
    assert landing["focused"] is False and landing["value"] == "" and landing["path"] == "/"


def test_eyebrow_is_editorial_text_with_a_short_blue_rule(homepage):
    eyebrow = homepage["landing"]["eyebrow"]
    assert eyebrow["tag"] == "SPAN" and eyebrow["text"] == "A private AI assistant"
    assert eyebrow["background"] == "rgba(0, 0, 0, 0)" and eyebrow["radius"] == "0px"
    assert eyebrow["ruleContent"] == '""' and eyebrow["ruleWidth"] == 28 and eyebrow["ruleHeight"] == 2
    assert eyebrow["ruleColor"] == "rgb(77, 163, 255)"                       # On the navy hero (Phase 4B).


def test_complete_composer_is_visible_on_the_first_desktop_screen(homepage):
    landing = homepage["landing"]
    if homepage["viewport"] != "desktop":
        pytest.skip("the composed first screen applies at 1440 x 900 and wider")
    # The working message box -- the field, Clear draft and Send -- is whole on the first screen.
    shell = landing["shell"]
    assert shell["top"] >= landing["header"]["bottom"] and shell["bottom"] <= landing["innerHeight"], shell
    for control in (landing["send"], landing["clear"]):
        assert control["bottom"] <= landing["innerHeight"], control


def test_composer_is_a_real_accessible_message_box_with_truthful_controls(homepage):
    landing = homepage["landing"]
    assert landing["inputTag"] == "TEXTAREA" and landing["labels"] == ["Message Kalillac AI"] and landing["rows"] >= 2
    assert landing["describedBy"] == "Nothing is sent until you press Send. Sending opens the chat."
    assert landing["sendName"] == "Send message" and landing["sendType"] == "submit"
    assert landing["clearName"] == "Clear draft" and "End & erase" not in landing["clearName"]
    assert landing["statusRole"] == "status" and landing["alertRole"] == "alert"
    # Nothing to send or clear yet: both are disabled until there is a draft.
    assert landing["sendDisabled"] is True and landing["clearDisabled"] is True
    # The composer contains no link: nothing in it can navigate.
    assert landing["links"] == 0
    for card in landing["cards"]:
        assert card["tag"] == "BUTTON" and card["type"] == "button" and card["href"] is None
    assert [c["name"] for c in landing["cards"]] == list(TASK_LABELS)
    for control in (landing["send"], landing["clear"], *landing["cards"]):
        assert control["height"] >= 36 and control["width"] >= 36


def test_no_unsupported_control_is_exposed_on_the_homepage(homepage):
    controls = homepage["landing"]["controls"]
    assert controls == ["TEXTAREA:textarea:Message Kalillac AI", "BUTTON:button:Clear draft",
                        "BUTTON:submit:Send message",
                        *[f"BUTTON:button:{label}" for label in TASK_LABELS]], controls
    for control in controls:
        for unsupported in ("file", "attach", "upload", "image", "photo", "voice", "microphone", "plan", "upgrade"):
            assert unsupported not in control.lower(), control


def test_trust_line_statements_stay_whole_on_every_viewport(homepage):
    for item in homepage["landing"]["trustItems"]:
        assert item["height"] <= item["fontSize"] * 1.8, item       # one line each
        assert item["right"] <= homepage["landing"]["innerWidth"]


def test_pointer_and_caret_styles(homepage):
    styles = homepage["styles"]
    assert styles["inputCursor"] == "text" and styles["shellCursor"] == "text"
    assert styles["caretColor"] == styles["inputColor"]
    light, dark = sorted((luminance(styles["caretColor"]), luminance(styles["shellBackground"])))
    assert (dark + 0.05) / (light + 0.05) >= 7
    assert styles["sendCursorEmpty"] == "default"
    assert styles["sendWithDraft"] == ["pointer", False, "pointer", False]
    assert styles["cardCursors"] == ["pointer"] * 4 and styles["ctaCursor"] == "pointer"
    for _, values in styles["decorative"]:
        assert values == []                 # Phase 4A: no decorative layer exists.


def test_clicking_anywhere_in_the_visible_input_focuses_it_and_stays_on_the_homepage(homepage):
    for state in homepage["typingAreaClicks"]:
        assert state["focused"] is True and state["path"] == "/" and state["session"] == [], state


def test_typing_new_lines_unicode_editing_and_clearing_stay_on_the_homepage(homepage):
    typed = homepage["typed"]
    assert typed["value"] == "first line\nsecond \u2713 \U0001F642 \u65e5\u672c\u8a9e" and typed["path"] == "/"
    assert typed["sendDisabled"] is False and typed["clearDisabled"] is False and typed["session"] == []
    assert homepage["edited"]["value"] == "replaced" and homepage["edited"]["path"] == "/"
    cleared = homepage["cleared"]
    assert cleared["value"] == "" and cleared["focused"] is True and cleared["path"] == "/"
    assert cleared["status"] == "Draft cleared." and cleared["sendDisabled"] is True and cleared["session"] == []


def test_empty_whitespace_and_over_limit_drafts_cannot_send(homepage):
    assert homepage["whitespace"]["sendDisabled"] is True
    after = homepage["whitespaceAfterSend"]
    assert after["path"] == "/" and after["session"] == [] and after["readOnly"] is False
    over = homepage["overLimit"]
    assert over["sendDisabled"] is True and over["invalid"] == "true"
    assert "too long" in over["status"] and over["count"] == "4,001 / 4,000"
    # The limit counts code points, as the chat service does: 4,000 emoji may be sent.
    at_limit = homepage["atLimitCodePoints"]
    assert at_limit["sendDisabled"] is False and at_limit["invalid"] is None and at_limit["count"] == "4,000 / 4,000"


def test_ime_composition_never_sends(homepage):
    for phase in ("during", "after"):
        state = homepage["ime"][phase]
        assert state["path"] == "/" and state["session"] == [] and state["value"] == "\u6f22\u5b57", (phase, state)


def test_examples_focus_the_composer_suggest_only_when_empty_and_never_navigate(homepage):
    for index, card in enumerate(homepage["cards"]):
        empty, draft = card["empty"], card["draft"]
        assert empty["focused"] is True and empty["value"] == "" and empty["path"] == "/"
        assert empty["placeholder"] == f"Try: {EXAMPLE_PROMPTS[index]}"
        assert draft["focused"] is True and draft["value"] == "keep my draft" and draft["path"] == "/"
        assert empty["session"] == draft["session"] == []
        assert empty["historyLength"] == draft["historyLength"] == homepage["landing"]["historyLength"]


def test_cta_focuses_the_composer_without_navigation(homepage):
    for name in ("ctaFromTop", "ctaFromBottom"):
        run = homepage[name]
        assert run["focused"] is True and run["path"] == "/" and "#" not in run["href"], name
        assert run["historyLength"] == homepage["landing"]["historyLength"] and run["session"] == [], name
        # The composer box lands fully visible below the sticky header.
        assert run["shell"]["top"] >= run["header"]["bottom"] - 1, (name, run["shell"], run["header"])
        assert run["shell"]["bottom"] <= run["innerHeight"] + 1, (name, run["shell"])


def test_scroll_is_smooth_or_immediate_according_to_motion_preference(homepage):
    samples = homepage["ctaFromBottom"]["samples"]
    assert samples[-1] < homepage["ctaFromBottom"]["start"]
    moving = [s for s in samples if s not in (samples[0], samples[-1])]
    if homepage["reduced"]:
        assert moving == [], samples                    # one immediate jump
    else:
        assert len(moving) >= 2, samples               # a visible, smooth movement


def test_keyboard_reaches_the_cta_the_composer_then_the_examples_with_visible_focus(homepage):
    stops = homepage["tabStops"]
    ids = [s["testid"] or s["id"] for s in stops]
    assert "button-start-session" in ids and "input-home-composer" in ids
    composer = ids.index("input-home-composer")
    assert ids.index("button-start-session") < composer
    # The disabled Clear draft and Send are skipped; the four examples follow at once.
    assert ids[composer + 1:composer + 5] == ["home-card"] * 4, ids
    for stop in stops:
        if stop["testid"] == "input-home-composer":
            # The message box shows the field's focus: a Kalillac-blue border and a 3px ring.
            assert stop["shellBorder"] == "rgb(0, 105, 255)" and "0px 0px 0px 3px" in stop["shellRing"], stop
        else:
            assert stop["outlineStyle"] != "none" and stop["outlineWidth"] >= 2, stop


def test_nothing_was_sent_stored_or_navigated(homepage):
    final = homepage["final"]
    assert final["path"] == "/" and final["historyLength"] == homepage["landing"]["historyLength"]
    assert final["session"] == [] and final["local"] == 0 and final["cookie"] == ""
    assert final["docScrollWidth"] <= final["innerWidth"]
    asked = [p for p in homepage["serverPaths"] if p.startswith("/app/") or p.startswith("/api/") or "POST" in p]
    # Phase 4B corrections: on an accounts deployment, the one session question and nothing else.
    assert asked in ([], ["/api/account/me"]) and (asked == [] or homepage["accounts"]), asked


# --- real 200% browser zoom ------------------------------------------------------------------------
#
# The browser's own page zoom (the profile zoom level that Ctrl+Plus and
# Settings > Page zoom set), in a 1440 x 900 window, with no viewport or
# device-pixel emulation. Driven with real key presses: Tab to the CTA, Enter,
# type, Enter -- which hands the draft to /app/.


@pytest.fixture(scope="module")
def real_zoom(tmp_path_factory):
    browser = require_browser_and_build()
    profile = tmp_path_factory.mktemp("edge-real-zoom-200")
    site = Site()
    site.child_passive = True
    r: dict = {}

    with site.http:
        with browser_page(browser, profile, (1440, 900), False, zoom_percent=200) as (devtools, session):
            page = Page(devtools, session)
            devtools.call("Page.navigate", {"url": site.http.origin + "/"}, session)
            time.sleep(0.5)
            page.eval(HOME_HELPERS)
            page.eval("for (let i = 0; i < 400 && !window.__hx.input(); i++) await window.__hx.wait(25);"
                      "await window.__hx.wait(400); return true;")
            r["viewport"] = page.eval("""return { innerWidth, innerHeight, dpr: devicePixelRatio,
              outer: [outerWidth, outerHeight], pinch: visualViewport.scale,
              docScrollWidth: document.documentElement.scrollWidth, bodyScrollWidth: document.body.scrollWidth };""")
            r["scrollX"] = page.eval("window.scrollTo(400, 0); await window.__hx.wait(100); "
                                     "const x = window.scrollX; window.scrollTo(0, 0); return x;")
            r["clipped"] = {}
            height = page.eval("return document.documentElement.scrollHeight;")
            for y in range(0, height, 300):
                page.eval(f"window.scrollTo(0, {y}); await window.__hx.wait(30); return true;")
                for item in page.eval(ZOOM_CLIPPING):
                    r["clipped"].setdefault(item, y)
            r["trust"] = page.eval("""const panel = document.querySelector('.m-trust-panel').getBoundingClientRect();
              const items = [...document.querySelectorAll('[data-testid="section-trust"] li')];
              return { panel: [panel.left, panel.right], innerWidth,
                       columns: getComputedStyle(document.querySelector('.m-trust-list')).gridTemplateColumns.split(' ').length,
                       texts: items.flatMap(li => [...li.querySelectorAll('h3, p')]).map(x => { const t = x.getBoundingClientRect();
                         return [x.textContent, t.left, t.right, parseFloat(getComputedStyle(x).fontSize)]; }) };""")
            page.eval("window.scrollTo(0, 0); window.__hx.blurAll(); return true;")

            # Keyboard only: Tab to the primary action; every focus ring must show.
            r["tabStops"] = []
            for _ in range(25):
                press(page, "Tab", "Tab", 9)
                time.sleep(0.1)
                stop = page.eval("""const e = document.activeElement, s = getComputedStyle(e);
                  return { text: (e.textContent || '').trim().slice(0, 40), testid: e.getAttribute('data-testid'),
                           outlineStyle: s.outlineStyle, outlineWidth: parseFloat(s.outlineWidth),
                           rect: window.__hx.rect(e), innerHeight, innerWidth };""")
                r["tabStops"].append(stop)
                if stop["testid"] == "button-start-session":
                    break
            press(page, "Enter", "Enter", 13, text="\r")
            time.sleep(1.6)
            r["afterCta"] = page.eval("""const hx = window.__hx;
              return { ...hx.state(), shell: hx.rect(hx.shell()), header: hx.rect(hx.header()),
                       innerHeight, innerWidth };""")

            # The composer works at 200%: type and send with the keyboard; the chat opens with it.
            devtools.call("Input.insertText", {"text": "Zoom check"}, session)
            press(page, "Enter", "Enter", 13, text="\r")
            deadline = time.monotonic() + 20
            while time.monotonic() < deadline:
                try:
                    if page.eval("return location.pathname === '/app/' && !!window.__HANDOFF_CHILD__ && "
                                 "document.querySelectorAll('#thread .msg-assistant').length >= 1;"):
                        break
                except AssertionError:
                    pass
                time.sleep(0.1)
            time.sleep(0.5)
            r["afterSend"] = page.eval("""const c = window.__HANDOFF_CHILD__;
              return { users: [...document.querySelectorAll('#thread .msg-user .bubble')].map(b => b.textContent),
                       assistants: document.querySelectorAll('#thread .msg-assistant').length,
                       requests: c.requests.map(q => q.body.message),
                       value: document.getElementById('composer-input').value,
                       shell: (b => ({top: b.top, bottom: b.bottom, right: b.right}))(
                         document.getElementById('composer-shell').getBoundingClientRect()),
                       innerHeight, innerWidth, path: location.pathname, search: location.search,
                       docScrollWidth: document.documentElement.scrollWidth };""")

    shutil.rmtree(profile, ignore_errors=True)
    return r


def test_real_zoom_is_the_browsers_own_200_percent_page_zoom(real_zoom):
    v = real_zoom["viewport"]
    # The window stays 1440 x 900; the browser's zoom halves the CSS viewport
    # and doubles device pixels per CSS pixel. It is not pinch zoom.
    assert v["outer"] == [1440, 900] and v["dpr"] == 2 and v["pinch"] == 1, v
    assert 600 <= v["innerWidth"] <= 720, v


def test_real_zoom_has_no_horizontal_clipping_or_sideways_scrolling(real_zoom):
    v = real_zoom["viewport"]
    assert v["docScrollWidth"] <= v["innerWidth"] and v["bodyScrollWidth"] <= v["innerWidth"], v
    assert real_zoom["scrollX"] == 0
    assert real_zoom["clipped"] == {}, real_zoom["clipped"]
    assert real_zoom["afterSend"]["docScrollWidth"] <= real_zoom["afterSend"]["innerWidth"]


def test_real_zoom_primary_action_is_keyboard_reachable_with_visible_focus(real_zoom):
    stops = real_zoom["tabStops"]
    assert stops[-1]["testid"] == "button-start-session", [s["text"] for s in stops]
    for stop in stops:
        assert stop["outlineStyle"] != "none" and stop["outlineWidth"] >= 2, stop
        box = stop["rect"]
        assert box["top"] >= 0 and box["bottom"] <= stop["innerHeight"] and box["right"] <= stop["innerWidth"] + 1, stop


def test_real_zoom_cta_focuses_a_visible_composer_and_stays_on_the_homepage(real_zoom):
    after = real_zoom["afterCta"]
    assert after["focused"] is True
    shell = after["shell"]
    assert shell["top"] >= after["header"]["bottom"] - 1 and shell["bottom"] <= after["innerHeight"] + 1, after
    assert shell["left"] >= 0 and shell["right"] <= after["innerWidth"] + 1
    assert after["path"] == "/" and "#" not in after["href"]


def test_real_zoom_composer_hands_off_and_the_chat_stays_usable(real_zoom):
    after = real_zoom["afterSend"]
    assert after["path"] == "/app/" and after["search"] == ""
    assert after["requests"] == ["Zoom check"] and after["users"] == ["Zoom check"]
    assert after["assistants"] == 1 and after["value"] == ""
    assert after["shell"]["bottom"] <= after["innerHeight"] + 1 and after["shell"]["right"] <= after["innerWidth"] + 1


def test_real_zoom_privacy_section_stays_readable(real_zoom):
    t = real_zoom["trust"]
    assert t["columns"] == 1                                                 # one column at 200%
    assert t["panel"][0] >= 0 and t["panel"][1] <= t["innerWidth"] + 1
    for text, left, right, size in t["texts"]:
        assert t["panel"][0] - 1 <= left and right <= t["panel"][1] + 1, text
        assert size >= 13, (text, size)
    assert any(MEMORY_SENTENCE in text for text, *_ in t["texts"])


# --- the /app/ workspace: header, empty state and composer (direct visit) --------------------------

APP_CHROME = r"""
for (let i = 0; i < 400 && !document.getElementById('composer-input'); i++) await new Promise(r => setTimeout(r, 25));
await new Promise(r => setTimeout(r, 300));
const q = s => document.querySelector(s);
const rect = el => { const b = el.getBoundingClientRect();
  return {left: b.left, top: b.top, right: b.right, bottom: b.bottom, width: b.width, height: b.height}; };
const header = q('.app-header'), logo = q('#brand-logo'), status = q('.session-status');
const visibleText = el => [...el.querySelectorAll('span')].filter(s => !s.children.length && !s.closest('.sr-only')
  && !s.matches('[aria-hidden="true"]') && s.getClientRects().length).map(s => s.textContent.trim()).join(' | ');
const named = el => ((el.getAttribute('aria-label') || '') + ' ' + el.textContent).toLowerCase();
return {
  innerWidth, innerHeight, docScrollWidth: document.documentElement.scrollWidth,
  headerBackground: getComputedStyle(header).backgroundColor, header: rect(header),
  logo: rect(logo), logoShown: !logo.hidden && getComputedStyle(logo).display !== 'none' && logo.naturalWidth > 0,
  logoAlt: logo.alt, wordmarkShown: getComputedStyle(q('#brand-name')).display !== 'none',
  status: visibleText(status), statusTitle: status.title, pill: !!q('.session-pill'),
  headerControls: [...header.querySelectorAll('a, button, input, select')].length,
  accountsMark: document.documentElement.getAttribute('data-kalillac-accounts'),
  fileInputs: document.querySelectorAll('input[type="file"], [accept], [capture]').length,
  unsupported: [...document.querySelectorAll('button, a')].filter(e => e.id !== 'spaces-drawer-upgrade'
    && /attach|upload|image|photo|voice|microphone|upgrade|\bplan\b|free plan/.test(named(e))).map(named),
  spacesUpgrade: (() => { const e = q('#spaces-drawer-upgrade');
    return e && { hidden: e.hidden, rendered: e.getClientRects().length > 0, display: getComputedStyle(e).display,
      href: e.getAttribute('href') }; })(),
  title: rect(q('.empty-title')), shell: rect(q('#composer-shell')), footer: rect(q('.app-footer')),
  cards: [...document.querySelectorAll('.hint')].map(rect),
  order: (() => { const t = q('.empty-title'), s = q('#composer-shell'), h = [...document.querySelectorAll('.hint')];
    const after = (a, b) => !!(a.compareDocumentPosition(b) & Node.DOCUMENT_POSITION_FOLLOWING);
    return after(t, s) && h.every(e => after(s, e)); })(),
  focused: document.activeElement === q('#composer-input'),
};
"""


def test_app_header_is_the_navy_bar_with_the_full_logo_and_a_truthful_status(app_composer):
    chrome = app_composer["chrome"]
    # Phase 4C.1: the chat's header is the site's navy bar (with the reversed logo), not a white one.
    assert chrome["headerBackground"] == "rgb(5, 13, 42)"
    assert chrome["header"]["height"] >= 64 and chrome["header"]["top"] == 0
    assert chrome["logoShown"] is True and chrome["wordmarkShown"] is False and chrome["logoAlt"] == "Kalillac AI"
    assert chrome["logo"]["width"] == (172 if app_composer["viewport"] == "desktop" else 128)
    # No generic pill, no plan badge: one plain status that is true for every visitor now.
    assert chrome["pill"] is False and chrome["headerControls"] == 0
    # The separating dot is decorative (aria-hidden); the words are what is announced.
    assert chrome["status"] == "Temporary session | Not saved", chrome["status"]
    assert "not saved to an account or a chat history" in chrome["statusTitle"]


def test_app_empty_state_groups_heading_composer_and_examples(app_composer):
    chrome = app_composer["chrome"]
    title, shell, footer = chrome["title"], chrome["shell"], chrome["footer"]
    assert chrome["order"] is True and chrome["focused"] is True
    # Heading, composer and examples read as one group, not a heading in the
    # middle and a composer stranded at the bottom of the screen.
    assert 0 < shell["top"] - title["bottom"] <= 120, (title, shell)
    assert all(card["top"] >= shell["bottom"] for card in chrome["cards"])
    assert footer["top"] >= max(card["bottom"] for card in chrome["cards"])
    assert title["top"] - chrome["header"]["bottom"] >= 24 and chrome["innerHeight"] - footer["bottom"] >= 24
    assert chrome["docScrollWidth"] <= chrome["innerWidth"]


def test_app_exposes_no_unsupported_control(app_composer):
    chrome = app_composer["chrome"]
    # No way to pick a file at all: no file input, nothing that accepts or captures one.
    assert chrome["fileInputs"] == 0
    # No control named for an unsupported feature or a plan. The one exception is checked on its own below.
    assert chrome["unsupported"] == [], chrome["unsupported"]
    # My Spaces' upgrade link (owner-approved /app/, 51a8e0d) is in the page but shown only to a free account; with no
    # accounts offered it stays hidden and takes no space.
    assert chrome["accountsMark"] is None
    assert chrome["spacesUpgrade"] == {"hidden": True, "rendered": False, "display": "none", "href": "/account/premium"}


def test_composer_padding_shows_text_cursor_and_focuses_the_field_on_direct_app(app_composer):
    check_composer_padding_shows_text_cursor_and_focuses_the_field(app_composer)


def test_padding_press_keeps_a_draft_unchanged_on_direct_app(app_composer):
    check_padding_press_keeps_a_draft_unchanged(app_composer)


def test_clicking_the_field_keeps_native_caret_placement_on_direct_app(app_composer):
    check_clicking_the_field_keeps_native_caret_placement(app_composer)


def test_send_click_is_not_intercepted_on_direct_app(app_composer):
    check_send_click_is_not_intercepted(app_composer)


def test_composer_cursor_and_caret_are_explicit_and_visible_on_direct_app(app_composer):
    check_composer_cursor_and_caret_are_explicit_and_visible(app_composer)


def test_composer_pages_have_no_horizontal_overflow_on_direct_app(app_composer):
    check_composer_pages_have_no_horizontal_overflow(app_composer)


def test_composer_box_has_a_hover_cue_on_direct_app(app_composer):
    check_composer_box_has_a_hover_cue(app_composer)


@pytest.fixture
def app_composer(direct_app):
    assert direct_app["path"] == "/app/"
    return direct_app


def test_cta_code_uses_reduced_motion_and_prevent_scroll():
    app = APP_TSX.read_text(encoding="utf-8")
    focus = app[app.index("function focusComposer("):app.index("/* What this deployment offers the homepage")]
    assert "behavior: prefersReducedMotion() ? 'auto' : 'smooth'," in focus
    assert "input.focus({ preventScroll: true });" in focus
    assert "location" not in focus and "navigate" not in focus
    home = app[app.index("function HomePage()"):app.index("type DocSectionProps")]
    assert "onClick={startSession}" in home
    # The composer itself holds no link: nothing in it can navigate.
    composer = app[app.index("function HomeComposer("):app.index("function focusComposer(")]
    assert "href" not in composer and "<Link" not in composer and "<a " not in composer
