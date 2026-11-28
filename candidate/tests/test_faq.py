"""The customer FAQ at /faq (site/src/faq): content rules, and the built page in a real browser.

Static checks read the structured content (site/src/faq/faq-content.ts) and hold it to the accuracy rules in
docs/FAQ-CONTENT.md: stable unique ids, only allowed links, account and file answers only where a deployment offers
them, and none of the claims the product does not make. Browser checks drive the BUILT site over loopback (the
test_homepage_handoff.py harness) at the exact 1440 x 900 desktop and 390 x 844 phone viewports, with trusted key
presses and typing: deployments without accounts, with accounts, and with accounts and files; Light and Dark;
disclosure keyboard use, search, the empty result, stable links, layout and the navigation entries. Nothing leaves
the machine and no chat or account request is made.
"""
from __future__ import annotations

import re
import shutil
import time

import pytest

from test_homepage_handoff import REPO, SITE, SITE_DIST, VIEWPORTS, Site, browser_page, require_browser_and_build
from test_route_navigation import Page

CONTENT = SITE / "src/faq/faq-content.ts"
PAGE_SOURCE = SITE / "src/faq/faq-page.tsx"
CATEGORIES = [
    ("getting-started", "Getting started"), ("accounts-and-memberships", "Accounts and memberships"),
    ("temporary-conversations", "Temporary conversations"), ("my-spaces", "My Spaces"),
    ("reasoning-modes", "Reasoning modes"), ("personalization", "Personalization"),
    ("documents", "Uploaded and generated documents"), ("my-files", "My Files and file availability"),
    ("usage-limits", "Usage limits"), ("billing", "Billing and subscriptions"), ("privacy-and-data", "Privacy and data"),
    ("security", "Security"), ("troubleshooting", "Troubleshooting"), ("contact-support", "Contacting customer support"),
]
DEPLOYMENTS = {"none": (), "accounts": ("accounts",), "files": ("accounts", "files")}
LINK = re.compile(r"\[([^\]]+)\]\(([^)]+)\)")
ALLOWED_PATHS = {"/", "/app/", "/privacy", "/terms", "/account", "/account/create", "/account/recovery",
                 "/account/premium", "/account/personalization", "/account/files", "/account/billing",
                 "/account/privacy", "/account/security"}
EXTERNAL = {"https://openai.com/policies/"}
CONTACT = "mailto:contact@arogetech.com"


# --- static: the structured content ------------------------------------------------------------------------

def content():
    """The content source without its comments (they describe the markup and would read as content)."""
    return re.sub(r"/[*].*?[*]/", "", CONTENT.read_text(encoding="utf-8"), flags=re.S)


def entries():
    """(id, when, the text of the entry's object) for every entry, from the source."""
    text = content()
    found = []
    for match in re.finditer(r"\{ id: '([a-z0-9-]+)',(?: when: '(accounts|files)',)? question:", text):
        end = text.find("\n      { id:", match.end())
        end = text.find("\n    ],", match.end()) if end == -1 else min(end, text.find("\n    ],", match.end()))
        found.append((match.group(1), match.group(2), text[match.start():end]))
    return found


def test_categories_are_the_fourteen_required_in_order():
    found = re.findall(r"\n    id: '([a-z0-9-]+)', title: '([^']+)'", content())
    assert found == CATEGORIES


def test_ids_are_unique_stable_link_targets():
    ids = [c for c, _ in CATEGORIES] + [e[0] for e in entries()]
    assert len(entries()) >= 60
    assert len(ids) == len(set(ids)), [i for i in ids if ids.count(i) > 1]
    assert all(re.fullmatch(r"[a-z][a-z0-9]*(-[a-z0-9]+)*", i) for i in ids)
    # Ids the page itself derives must not collide with content ids.
    assert not [i for i in ids if i.endswith(("-question", "-answer", "-title"))]


def test_links_are_internal_known_and_their_fragments_exist():
    ids = {c for c, _ in CATEGORIES} | {e[0] for e in entries()}
    for label, href in LINK.findall(customer_text()):
        if href.startswith("#"):
            assert href[1:] in ids, href
        elif href.startswith("mailto:"):
            assert href == CONTACT and label == CONTACT[len("mailto:"):]
        elif href.startswith("http"):
            assert href in EXTERNAL, href
        else:
            path, _, fragment = href.partition("#")
            assert path in ALLOWED_PATHS, href
            if path == "/privacy":
                privacy = (SITE / "src/App.tsx").read_text(encoding="utf-8")
                assert f"['{fragment}', " in privacy or not fragment, href
            if path == "/terms":
                assert f"['{fragment}', " in (SITE / "src/App.tsx").read_text(encoding="utf-8") or not fragment, href


def test_account_links_appear_only_where_accounts_are_offered():
    """A deployment without accounts must never be sent to /account: such links live only in entries shown with
    accounts, or in their accounts/files variants -- never in a base answer that every deployment shows."""
    for entry_id, when, body in entries():
        base = body.split("accounts: [")[0].split("files: [")[0]
        if when is None:
            assert "](/account" not in base, entry_id
            # A fragment link from a base answer may only point to an entry every deployment shows.
            for _, href in LINK.findall(base):
                if href.startswith("#"):
                    target = [e for e in entries() if e[0] == href[1:]]
                    assert not target or target[0][1] is None, (entry_id, href)


UNSUPPORTED = [
    r"end-to-end encrypted", r"encrypted at rest", r"zero[- ]knowledge", r"military", r"bank[- ]grade",
    r"\bguarantee", r"never (stored|logged|kept)", r"\$\s?\d", r"\bUSD\b", r"refund", r"priority support",
    r"respond(s)? within", r"24/7", r"\bexport", r"permanently (deleted|erased)", r"/api/",
    r"\bstudents?\b", r"\bexperiment", r"Aroge Tech", r"\bLLC\b",
]


def customer_text():
    """Every string literal of the content: what a customer can read (questions, answers, titles, keywords)."""
    region = content()[content().index("export const FAQ"):content().index("export function resolveEntry")]
    strings = re.findall(r"'((?:[^'\\]|\\.)*)'", region)
    assert len(strings) > 200
    return "\n".join(strings)


def test_content_makes_none_of_the_claims_the_product_does_not():
    text = customer_text()
    for pattern in UNSUPPORTED:
        found = re.search(pattern, text, re.I)
        assert not found, (pattern, found and text[max(0, found.start() - 60):found.end() + 60])
    # The only statements about end-to-end encryption and wiping are the accurate negative ones.
    assert text.count("end-to-end") == 2 and "Kalillac doesn’t offer end-to-end encryption." in text
    assert [m.start() for m in re.finditer("secure wipe", text)] == [text.index("isn’t a secure wipe") + len("isn’t a ")]
    # Server-configured amounts are never written: prices and account allowances come from the Premium page.
    assert not re.search(r"\b(20|200|250|300)\b", text)
    assert "10 successful responses per browser per UTC day" in text      # the published anonymous allowance
    # The storage words may not appear anywhere in the FAQ's files (test_homepage_handoff storage contract).
    for path in (CONTENT, PAGE_SOURCE, SITE / "src/faq/faq.css"):
        assert not re.search(r"localStorage|sessionStorage", path.read_text(encoding="utf-8")), path


def test_page_reads_no_deployment_mark_itself():
    """Only App.tsx reads the deployment marks (test_staging_files): the FAQ receives them."""
    for path in (CONTENT, PAGE_SOURCE):
        assert "getAttribute('data-kalillac" not in path.read_text(encoding="utf-8")


def test_chat_footer_links_to_the_faq():
    page = (REPO / "frontend/index.html").read_text(encoding="utf-8")
    footer = page[page.index('<footer class="app-footer">'):page.index("</footer>", page.index('<footer class="app-footer">'))]
    assert re.findall(r'<a href="([^"]+)"', footer) == ["/privacy", "/terms", "/faq"]
    assert '<a href="/faq" target="_blank" rel="noopener">FAQ</a>' in footer


def test_built_faq_entry_and_sitemap():
    html = (SITE_DIST / "faq.html").read_text(encoding="utf-8")
    assert "<title>FAQ — Kalillac AI</title>" in html and 'href="https://kalillac.ai/faq"' in html
    assert "<loc>https://kalillac.ai/faq</loc>" in (SITE_DIST / "sitemap.xml").read_text(encoding="utf-8")
    # Its own chunk: the homepage entry does not carry the FAQ's content.
    main = [p for p in (SITE_DIST / "assets").glob("index-*.js")]
    assert main and not any("Frequently asked questions" in p.read_text(encoding="utf-8") for p in main)
    assert any("Frequently asked questions" in p.read_text(encoding="utf-8") for p in (SITE_DIST / "assets").glob("faq-page-*.js"))


# --- browser ---------------------------------------------------------------------------------------------

READY = "document.querySelector('[data-testid=\"faq-page\"] .doc-updated')"
KEYS = {"Tab": ("Tab", 9), "Enter": ("Enter", 13), " ": ("Space", 32), "Escape": ("Escape", 27)}


class Faq(Page):
    def open(self, url, ready=READY):
        self.dt.call("Page.navigate", {"url": url}, self.session)
        self.wait_for(ready)
        time.sleep(0.15)

    def press(self, key, shift=False):
        code, vk = KEYS[key]
        for kind in ("keyDown", "keyUp"):
            params = {"type": kind, "key": key, "code": code, "windowsVirtualKeyCode": vk, "modifiers": 8 if shift else 0}
            if key in ("Enter", " ") and kind == "keyDown":
                params["text"] = "\r" if key == "Enter" else " "
            self.dt.call("Input.dispatchKeyEvent", params, self.session)
        time.sleep(0.08)

    def type(self, text):
        self.dt.call("Input.insertText", {"text": text}, self.session)
        time.sleep(0.05)

    def state(self):
        return self.eval("""
          const shown = (el) => !!el && el.offsetParent !== null;
          return {
            categories: [...document.querySelectorAll('.faq-category')].map(s => s.id),
            headings: [...document.querySelectorAll('.faq-category h2')].map(h => h.textContent),
            items: [...document.querySelectorAll('.faq-item')].map(i => i.id),
            open: [...document.querySelectorAll('.faq-item')].filter(i => !i.querySelector('.faq-answer').hidden).map(i => i.id),
            status: document.querySelector('[data-testid="faq-status"]').textContent,
            empty: shown(document.querySelector('[data-testid="faq-empty"]')),
            nav: [...document.querySelectorAll('[data-testid="faq-categories"] a')].map(a => a.getAttribute('href')),
            accountLinks: document.querySelectorAll('a[href^="/account"]').length,
            unavailable: [...document.querySelectorAll('.faq-unavailable')].map(p => p.closest('section').id),
            marks: document.querySelectorAll('mark').length,
            active: document.activeElement && (document.activeElement.id || document.activeElement.dataset.testid || ''),
            hash: location.hash, overflow: document.documentElement.scrollWidth - document.documentElement.clientWidth,
          };""")


@pytest.fixture(scope="module")
def browser():
    return require_browser_and_build()


def run(browser, tmp_path_factory, check, viewport="desktop", marks=(), scheme="light"):
    profile = tmp_path_factory.mktemp("edge-faq")
    site = Site()
    site.marks = marks
    with site.http:
        with browser_page(browser, profile, VIEWPORTS[viewport], viewport == "mobile") as (dt, sid):
            page = Faq(dt, sid)
            dt.call("Emulation.setEmulatedMedia", {"features": [{"name": "prefers-color-scheme", "value": scheme}]}, sid)
            result = check(page, site.http.origin)
    shutil.rmtree(profile, ignore_errors=True)
    return result


@pytest.mark.parametrize("deployment", DEPLOYMENTS)
def test_each_deployment_shows_exactly_what_it_offers(browser, tmp_path_factory, deployment):
    marks = DEPLOYMENTS[deployment]
    seen = run(browser, tmp_path_factory, lambda page, origin: (page.open(origin + "/faq"), page.state())[1], marks=marks)
    expected = [e[0] for e in entries() if e[1] is None or e[1] in marks]
    assert seen["categories"] == [c for c, _ in CATEGORIES] and seen["headings"] == [t for _, t in CATEGORIES]
    assert seen["items"] == expected and seen["open"] == [] and not seen["empty"]
    assert seen["nav"] == ["#" + c for c, _ in CATEGORIES]
    if deployment == "none":
        assert seen["accountLinks"] == 0
        assert seen["unavailable"] == ["my-spaces", "documents", "my-files"]
    elif deployment == "accounts":
        assert seen["unavailable"] == ["documents", "my-files"]
    else:
        assert seen["unavailable"] == []
    assert seen["overflow"] <= 0


def test_page_structure_and_names(browser, tmp_path_factory):
    def check(page, origin):
        page.open(origin + "/faq")
        return page.eval("""
          const ids = [...document.querySelectorAll('[id]')].map(e => e.id);
          const buttons = [...document.querySelectorAll('.faq-question button')];
          return {
            title: document.title, h1: [...document.querySelectorAll('h1')].map(h => h.textContent),
            dupes: ids.filter((id, i) => ids.indexOf(id) !== i),
            buttonsOk: buttons.every(b => b.closest('h3') && b.getAttribute('aria-expanded') === 'false'
              && document.getElementById(b.getAttribute('aria-controls'))?.hidden === true && b.textContent.trim().length > 5),
            label: document.querySelector('label[for="faq-search-input"]')?.textContent,
            search: document.querySelector('form[role="search"]') !== null,
            live: document.querySelector('[data-testid="faq-status"]').getAttribute('aria-live'),
            skip: document.querySelector('[data-testid="link-skip-to-content"]') !== null,
            main: document.querySelector('main#main') !== null,
            canonical: document.querySelector('link[rel=canonical]').href,
            footerFaq: document.querySelector('[data-testid="link-footer-faq"]')?.getAttribute('href'),
          };""")
    seen = run(browser, tmp_path_factory, check)
    assert seen["title"] == "FAQ — Kalillac AI" and seen["h1"] == ["Frequently asked questions"]
    assert seen["dupes"] == [] and seen["buttonsOk"] is True
    assert seen["label"] == "Search questions and answers" and seen["search"] and seen["live"] == "polite"
    assert seen["skip"] and seen["main"] and seen["canonical"] == "https://kalillac.ai/faq" and seen["footerFaq"] == "/faq"


def test_answers_open_and_close_with_the_keyboard(browser, tmp_path_factory):
    def check(page, origin):
        page.open(origin + "/faq")
        page.eval("document.getElementById('what-is-kalillac-question').focus(); return true;")
        out = [page.state()["active"]]
        page.press("Enter")
        out.append(page.eval("""const b = document.getElementById('what-is-kalillac-question');
          const a = document.getElementById('what-is-kalillac-answer');
          return [b.getAttribute('aria-expanded'), a.hidden, a.offsetParent !== null, getComputedStyle(b).outlineStyle];"""))
        page.press(" ")
        out.append(page.eval("return [document.getElementById('what-is-kalillac-question').getAttribute('aria-expanded'), document.getElementById('what-is-kalillac-answer').hidden];"))
        page.press("Tab")
        out.append(page.state()["active"])
        page.press("Enter")
        page.press("Tab")
        out.append(page.eval("return document.activeElement.closest('.faq-answer')?.id ?? document.activeElement.id;"))
        return out
    seen = run(browser, tmp_path_factory, check)
    assert seen[0] == "what-is-kalillac-question"
    assert seen[1][:3] == ["true", False, True] and seen[1][3] != "none"      # visible focus ring
    assert seen[2] == ["false", True]
    assert seen[3] == "how-to-start-question"
    # With "How do I start?" open, Tab moves into its answer's first link.
    assert seen[4] == "how-to-start-answer"


def test_search_matches_questions_and_answers_and_announces(browser, tmp_path_factory):
    def check(page, origin):
        page.open(origin + "/faq")
        page.eval("document.getElementById('faq-search-input').focus(); return true;")
        page.type("erase")
        time.sleep(0.7)
        erase = page.state()
        page.eval("const i = document.getElementById('faq-search-input'); i.select(); return true;")
        page.type("cant open older")          # no apostrophe typed; the question has ’
        time.sleep(0.7)
        apostrophe = page.state()
        page.eval("const i = document.getElementById('faq-search-input'); i.select(); return true;")
        page.type("SPACES rename")
        time.sleep(0.7)
        words = page.state()
        page.press("Escape")
        time.sleep(0.7)
        cleared = page.state()
        return erase, apostrophe, words, cleared
    erase, apostrophe, words, cleared = run(browser, tmp_path_factory, check, marks=DEPLOYMENTS["files"])
    assert "end-and-erase" in erase["items"] and "erase-not-confirmed" in erase["items"]
    assert all(i in {e[0] for e in entries()} for i in erase["items"])
    assert erase["status"] == f"{len(erase['items'])} answers match “erase”." and erase["marks"] > 0
    assert erase["nav"] and all(href[1:] in erase["categories"] for href in erase["nav"])
    assert apostrophe["items"] == ["expired-file"]
    assert words["items"] == ["delete-space"] and words["status"] == "1 answer matches “SPACES rename”."
    assert cleared["status"] == "" and len(cleared["items"]) == len(entries()) and cleared["marks"] == 0


def test_an_empty_search_says_so_and_offers_ways_on(browser, tmp_path_factory):
    def check(page, origin):
        page.open(origin + "/faq")
        page.eval("document.getElementById('faq-search-input').focus(); return true;")
        page.type("zzqxv blorp")
        time.sleep(0.7)
        empty = page.state()
        text = page.eval("return document.querySelector('[data-testid=\"faq-empty\"]').innerText;")
        page.eval("document.querySelector('[data-testid=\"faq-empty-contact\"]').click(); return true;")
        page.wait_for("!document.getElementById('how-to-contact-answer').hidden")
        time.sleep(0.3)
        contact = page.state()
        page.eval("document.getElementById('faq-search-input').focus(); return true;")
        page.type("zzqxv")
        time.sleep(0.2)
        page.eval("document.querySelector('[data-testid=\"faq-empty-clear\"]').click(); return true;")
        time.sleep(0.6)
        return empty, text, contact, page.state()
    empty, text, contact, cleared = run(browser, tmp_path_factory, check)
    assert empty["empty"] and empty["items"] == [] and empty["categories"] == [] and empty["nav"] == []
    assert empty["status"] == "No answers match “zzqxv blorp”."
    assert text.startswith("No answers match “zzqxv blorp”") and "Clear search" in text and "Contact support" in text
    assert not contact["empty"] and "how-to-contact" in contact["open"] and contact["active"] == "how-to-contact-question"
    assert not cleared["empty"] and cleared["active"] == "faq-search-input" and len(cleared["items"]) > 30


def test_links_to_questions_and_categories_are_stable(browser, tmp_path_factory):
    def check(page, origin):
        out = {}
        page.open(origin + "/faq#end-and-erase")
        page.wait_for("document.activeElement && document.activeElement.id === 'end-and-erase-question'")
        out["question"] = page.eval("""const r = document.getElementById('end-and-erase').getBoundingClientRect();
          return [!document.getElementById('end-and-erase-answer').hidden, r.top >= 0 && r.top < innerHeight / 2];""")
        page.open(origin + "/faq#usage-limits")
        page.wait_for("document.activeElement && document.activeElement.id === 'usage-limits-title'")
        out["category"] = page.eval("const r = document.getElementById('usage-limits').getBoundingClientRect(); return r.top >= 0 && r.top < innerHeight / 2;")
        # A search that hides the target is cleared when its link is followed.
        page.eval("document.getElementById('faq-search-input').focus(); return true;")
        page.type("cookie")
        time.sleep(0.3)
        page.eval("location.hash = '#message-length'; return true;")
        page.wait_for("!document.getElementById('message-length-answer').hidden")
        out["cleared"] = page.eval("return document.getElementById('faq-search-input').value;")
        out["permalink"] = page.eval("return document.querySelector('[data-testid=\"faq-link-message-length\"]').getAttribute('href');")
        # An answer this deployment does not show: a fresh load opens the page normally at its top.
        page.open(origin + "/privacy", ready="document.querySelector('.doc-updated')")
        page.open(origin + "/faq#create-an-account")
        out["absent"] = page.eval("return [document.getElementById('create-an-account'), Math.round(scrollY)];")
        return out
    seen = run(browser, tmp_path_factory, check)
    assert seen["question"] == [True, True] and seen["category"] is True
    assert seen["cleared"] == "" and seen["permalink"] == "#message-length"
    assert seen["absent"] == [None, 0]


@pytest.mark.parametrize("viewport", ["desktop", "mobile"])
def test_layout_is_responsive_and_touch_sized(browser, tmp_path_factory, viewport):
    def check(page, origin):
        page.open(origin + "/faq")
        return page.eval("""
          const toc = document.querySelector('.faq-toc').getBoundingClientRect();
          const body = document.querySelector('.faq-body').getBoundingClientRect();
          const small = (sel) => [...document.querySelectorAll(sel)].filter(e => { const r = e.getBoundingClientRect();
            return r.width > 0 && (r.height < 44 || r.width < 44); }).length;
          return { tocLeftOfBody: toc.right <= body.left + 1, tocAboveBody: toc.bottom <= body.top + 1,
                   sticky: getComputedStyle(document.querySelector('.faq-toc')).position,
                   smallButtons: small('.faq-question button'), smallNav: small('.faq-toc a'),
                   field: document.getElementById('faq-search-input').getBoundingClientRect().height,
                   overflow: document.documentElement.scrollWidth - document.documentElement.clientWidth };""")
    seen = run(browser, tmp_path_factory, check, viewport=viewport)
    assert seen["overflow"] <= 0 and seen["smallButtons"] == 0 and seen["field"] >= 44
    if viewport == "desktop":
        assert seen["tocLeftOfBody"] and seen["sticky"] == "sticky"
    else:
        assert seen["tocAboveBody"] and seen["sticky"] == "static" and seen["smallNav"] == 0


CONTRAST = """
const rgb = (c) => c.match(/[\\d.]+/g).slice(0, 3).map(Number);
const lum = (c) => { const v = rgb(c).map(x => x / 255).map(x => x <= 0.03928 ? x / 12.92 : ((x + 0.055) / 1.055) ** 2.4);
  return 0.2126 * v[0] + 0.7152 * v[1] + 0.0722 * v[2]; };
const ratio = (a, b) => { const [x, y] = [lum(a), lum(b)].sort((p, q) => q - p); return (x + 0.05) / (y + 0.05); };
const bg = (el) => { while (el) { const c = getComputedStyle(el).backgroundColor; if (!/rgba\\(0, 0, 0, 0\\)|transparent/.test(c)) return c; el = el.parentElement; }
  return getComputedStyle(document.body).backgroundColor; };
// The title band is painted by .doc-head::before: measure what sits on it against the band's lightest stop.
const pair = (el) => ratio(getComputedStyle(el).color, el.closest('.doc-head') && !el.matches('input') ? 'rgb(10, 34, 99)' : bg(el));
"""


@pytest.mark.parametrize("scheme", ["light", "dark"])
def test_light_and_dark_appearances_are_readable(browser, tmp_path_factory, scheme):
    def check(page, origin):
        page.open(origin + "/faq")
        page.eval("document.getElementById('end-and-erase-question').click(); document.getElementById('faq-search-input').focus(); return true;")
        page.type("erase")
        time.sleep(0.7)
        return page.eval(CONTRAST + """
          return { theme: document.documentElement.getAttribute('data-theme'),
                   question: pair(document.querySelector('.faq-question button')),
                   answer: pair(document.querySelector('.faq-answer:not([hidden]) p')),
                   link: pair(document.querySelector('.faq-answer:not([hidden]) a')),
                   mark: pair(document.querySelector('mark')),
                   heading: pair(document.querySelector('.faq-category h2')),
                   toc: pair(document.querySelector('.faq-toc a')),
                   status: pair(document.querySelector('[data-testid="faq-status"]')),
                   input: pair(document.getElementById('faq-search-input')) };""")
    seen = run(browser, tmp_path_factory, check, scheme=scheme)
    assert seen.pop("theme") == scheme
    low = {name: round(value, 2) for name, value in seen.items() if value < 4.5}
    assert low == {}, low


def test_footer_entry_reaches_the_faq_from_every_site_page(browser, tmp_path_factory):
    def check(page, origin):
        out = []
        for path, ready in (("/", "document.querySelector('[data-testid=\"section-hero\"]')"),
                            ("/privacy", "document.querySelector('.doc-updated')"),
                            ("/terms", "document.querySelector('.doc-updated')")):
            page.open(origin + path, ready=ready)
            page.eval("window.scrollTo(0, document.body.scrollHeight); return true;")
            time.sleep(0.3)
            page.eval("document.querySelector('[data-testid=\"link-footer-faq\"]').click(); return true;")
            page.wait_for(READY)
            time.sleep(0.4)
            out.append([page.eval("return location.pathname;"), page.eval("return Math.round(scrollY);"),
                        page.eval("return document.activeElement.classList.contains('doc-title');")])
        return out
    seen = run(browser, tmp_path_factory, check)
    # In-app navigation: the FAQ opens at its top, its heading focused (as Privacy and Terms do).
    assert seen == [["/faq", 0, True]] * 3


def test_faq_loads_nothing_on_other_pages(browser, tmp_path_factory):
    def check(page, origin):
        page.dt.call("Network.enable", {}, page.session)
        page.open(origin + "/", ready="document.querySelector('[data-testid=\"section-hero\"]')")
        time.sleep(1)
        return [e["params"]["request"]["url"] for e in page.dt.events if e.get("method") == "Network.requestWillBeSent"]
    requests = run(browser, tmp_path_factory, check)
    assert requests and not any("faq-page" in url for url in requests)
