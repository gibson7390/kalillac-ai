"""The customer FAQ at /faq (site/src/faq): content rules, and the built page in a real browser.

Static checks read the structured content (site/src/faq/faq-content.ts) and hold it to the accuracy rules in
docs/FAQ-CONTENT.md: stable unique ids, only allowed links, account and file answers only where a deployment offers
them, and none of the claims the product does not make. Browser checks drive the BUILT site over loopback (the
test_homepage_handoff.py harness) at the exact 1440 x 900 desktop and 390 x 844 phone viewports, with trusted key
presses and typing: deployments without accounts, with accounts, and with accounts and files; Light and Dark;
disclosure keyboard use, search, the empty result, stable links, layout and the navigation entries. Nothing leaves
the machine and no chat or account request is made.

The FAQ is withheld from the commercial release until it is accepted (owner, 2026-12-06): no route, link, built entry
or sitemap entry reaches it. The content checks still hold its sources to the rules; the checks that need the page
served are skipped with WITHHELD's reason, and the navigation checks prove it stays unreachable. Reverting the
withholding commit restores the page and these checks together.
"""
from __future__ import annotations

import re
import shutil
import time

import pytest

from test_homepage_handoff import REPO, SITE, SITE_DIST, VIEWPORTS, Site, browser_page, require_browser_and_build
from test_route_navigation import Page

WITHHELD = pytest.mark.skip(reason="FAQ withheld from the commercial release pending acceptance: /faq is not served")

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
ALLOWED_PATHS = {"/", "/app/", "/privacy", "/terms", "/premium-terms", "/account", "/account/create", "/account/recovery",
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


def answers_of(entry_id):
    """Every answer text of one entry (base and variants), as one string per answer field."""
    body = [b for i, _, b in entries() if i == entry_id][0]
    fields = {}
    for name, start in [(m.group(1), m.end()) for m in re.finditer(r"\b(answer|accounts|files): \[", body)]:
        depth, at = 1, start
        while depth:                      # to the field's closing bracket, skipping over string literals
            if body[at] == "'":
                at = body.index("'", at + 1)
            elif body[at] in "[]":
                depth += 1 if body[at] == "[" else -1
            at += 1
        fields[name] = " ".join(re.findall(r"'((?:[^'\\]|\\.)*)'", body[start:at - 1]))
    return fields


def test_the_server_contracts_the_conditional_answers_rely_on():
    """Read from the accepted server source, independently of the FAQ: the deployment settings that make an account
    capability vary while the accounts/files marks stay the same. The FAQ's wording is conditional because of each;
    if one of these contracts changes, the answers named here must be reviewed."""
    app = (REPO / "candidate/app_fastapi_candidate.py").read_text(encoding="utf-8")
    router = (REPO / "candidate/kalillac_files/router.py").read_text(encoding="utf-8")
    accounts = (REPO / "candidate/kalillac_accounts/router.py").read_text(encoding="utf-8")
    store = (REPO / "candidate/kalillac_files/store.py").read_text(encoding="utf-8")
    retention = (REPO / "candidate/kalillac_files/retention.py").read_text(encoding="utf-8")
    spaces = (REPO / "candidate/kalillac_spaces/config.py").read_text(encoding="utf-8")
    pages = (SITE / "src/account/account-pages.tsx").read_text(encoding="utf-8")
    # F4: adding files needs Premium only with KALILLAC_FILES_TIER=paid; "any" lets every signed-in account add them
    # (documents-plan, create-documents, upload-files, free-and-premium).
    assert 'if _files_tier not in {"paid", "any"}:' in app
    assert 'return self.required_tier == "any" or found.paid is True' in router
    # F2: two registration flows (create-an-account), self-service deletion only with account security
    # (delete-account), Spaces admission by an allowlist that admits nobody when empty (Spaces answers), checkout
    # asking for verification only where the server reports it (verify-email, upgrade), password reset and
    # verification that may be unavailable (forgot-password).
    assert '"contract": "email-first-v1" if registration_http is not None else "legacy-v1"' in accounts
    assert "const deletionOffered = !!securityOffers?.deletion_request;" in pages
    assert "An empty KALILLAC_SPACES_BETA_ACCOUNT_IDS grants access to nobody." in spaces
    assert "const needsVerification = tier === 'free' && emailVerified === false;" in pages
    assert "'Password reset isn’t available right now'" in pages
    # F3: five searches per rolling ten minutes, per temporary session, and per account across Space conversations.
    assert "SESSION_SEARCH_LIMIT = 5" in app and "SESSION_SEARCH_WINDOW = 600" in app
    assert 'return SESSION_STATE.setdefault(sid, {"memory": [], "search_times": []})' in app
    assert 'return _SPACE_SEARCH_STATE.setdefault(user_id, {"memory": [], "search_times": []})' in app
    # F5: 30 days of availability, then removal by the scheduled cleanup after the configured delay (0 days unless
    # set) plus a one-hour safety margin, not at the end of the 30 days.
    assert "retention=timedelta(days=30)" in store and "SAFETY_MARGIN = timedelta(hours=1)" in retention
    assert 'os.getenv("KALILLAC_FILES_DELETE_AFTER_EXPIRY_DAYS", "0")' in app


# Wording the acceptance found assumed an account capability the marks do not establish (F2, F4), a search allowance
# per conversation in Spaces (F3), or file retention of exactly 30 days (F5). None may return in any answer.
ASSUMPTIONS = [
    "you need it before starting a paid plan", "You’ll need a verified email address first",
    "Spaces are part of every Kalillac account", "An account adds [My Spaces]", "A free account adds My Spaces",
    "A free account includes temporary chat and My Spaces", "Yes, with Kalillac Premium",
    "Creating and uploading files are part of Kalillac Premium", "Kalillac Premium adds creating",
    "In [Privacy & data](/account/privacy), choose Request account deletion", "Yes. In [Personalization]",
    "A conversation can make up to five searches", "for 30 days each",
]


def test_no_answer_assumes_a_capability_the_deployment_may_not_have():
    text = customer_text()
    assert [a for a in ASSUMPTIONS if a in text] == []


def test_answers_are_true_in_every_supported_configuration():
    # F2: both registration flows (legacy-v1: email and password at once; email-first-v1: an emailed link first).
    create = answers_of("create-an-account")["answer"]
    assert "choose a password straight away" in create and "first emails you a link" in create
    # F2: availability that no public contract establishes is stated conditionally.
    assert "may not be available to every account" in answers_of("what-are-spaces")["answer"]
    assert "doesn’t depend on Free or Premium" in answers_of("spaces-plan")["answer"]
    assert answers_of("delete-account")["answer"].startswith("If your account’s [Privacy & data]")
    assert "If your address isn’t verified" in answers_of("verify-email")["answer"]
    assert "Where [Plan & billing](/account/billing) offers it" in answers_of("upgrade")["answer"]
    assert "isn’t available on this service right now, that page says so" in answers_of("forgot-password")["answer"]
    assert answers_of("default-mode")["answer"].startswith("Where your account’s [Personalization]")
    assert answers_of("response-length")["files"].startswith("Where your account’s [Personalization]")
    assert answers_of("limits-with-account")["answer"].startswith("Where this service sets daily limits")
    # F4: either tier.
    plan = answers_of("documents-plan")["answer"]
    assert "part of Kalillac Premium or included with every account" in plan and "[My Files](/account/files)" in plan
    for entry in ("create-documents", "upload-files"):
        assert "[which plans do](#documents-plan) depends on this service" in answers_of(entry)["answer"], entry
    # F3: per temporary conversation; per account across Space conversations, with no new allowance.
    for entry in ("web-search", "search-limit"):
        fields = answers_of(entry)
        assert "each conversation can make up to five searches in any ten minutes" in fields["answer"], entry
        assert "Spaces" not in fields["answer"], entry                        # production has no Spaces
        assert "In Spaces, the limit belongs to your account" in fields["accounts"], entry
        assert "starting another Space conversation doesn’t add searches" in fields["accounts"], entry
    # F5: availability, then inaccessible, then a later scheduled removal, with no erasure promise.
    for entry, field in (("what-is-kept", "files"), ("how-long-files", "answer")):
        text = answers_of(entry)[field]
        assert "available for 30 days" in text and "can no longer be downloaded" in text, entry
        assert "isn’t removed at that moment: a later scheduled cleanup removes it from storage" in text, entry
    assert "aren’t a promise to erase every copy" in answers_of("how-long-files")["answer"]


def test_page_reads_no_deployment_mark_itself():
    """Only App.tsx reads the deployment marks (test_staging_files): the FAQ receives them."""
    for path in (CONTENT, PAGE_SOURCE):
        assert "getAttribute('data-kalillac" not in path.read_text(encoding="utf-8")


def test_the_chat_footer_does_not_link_to_the_withheld_faq():
    page = (REPO / "frontend/index.html").read_text(encoding="utf-8")
    footer = page[page.index('<footer class="app-footer">'):page.index("</footer>", page.index('<footer class="app-footer">'))]
    assert re.findall(r'<a href="([^"]+)"', footer) == ["/privacy", "/terms"]
    assert "/faq" not in page


def test_the_withheld_faq_is_not_built_listed_or_bundled():
    # No flat entry, no sitemap entry, and none of its code or content in any built asset.
    assert not (SITE_DIST / "faq.html").exists()
    assert "/faq" not in (SITE_DIST / "sitemap.xml").read_text(encoding="utf-8")
    assets = list((SITE_DIST / "assets").glob("*.js"))
    assert assets and not list((SITE_DIST / "assets").glob("faq-page-*"))
    assert not any("Frequently asked questions" in p.read_text(encoding="utf-8") for p in assets)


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


@WITHHELD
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


@WITHHELD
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


@WITHHELD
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


@WITHHELD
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


@WITHHELD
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


@WITHHELD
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


MALFORMED = ["%", "%E0%A4%A", "%ZZ", "what-is-kalillac%", "%E0%A4"]
ERRORS = ("window.__faqErrors = []; addEventListener('error', e => __faqErrors.push(String(e.message)));"
          "addEventListener('unhandledrejection', e => __faqErrors.push(String(e.reason)));")
PAGE_STATE = """return { faq: !!document.querySelector('[data-testid="faq-page"] .doc-updated'),
  failed: /Something went wrong/.test(document.body.innerText), header: !!document.querySelector('header'),
  items: document.querySelectorAll('.faq-item').length, errors: window.__faqErrors,
  open: [...document.querySelectorAll('.faq-item')].filter(i => !i.querySelector('.faq-answer').hidden).map(i => i.id),
  active: document.activeElement && (document.activeElement.id || document.activeElement.tagName),
  query: document.getElementById('faq-search-input')?.value, y: Math.round(scrollY) };"""


@WITHHELD
def test_malformed_and_unknown_fragments_never_break_the_page(browser, tmp_path_factory):
    """A fragment is the visitor's own address: a malformed percent-escape (F1), an unknown id or an answer this
    deployment does not show is ignored, on arrival and while the FAQ is open, with nothing thrown, the page and its
    shell intact, and the search, open answers and focus left as they were; valid links and Back/Forward still work."""
    def check(page, origin):
        page.dt.call("Runtime.enable", {}, page.session)
        page.dt.call("Page.addScriptToEvaluateOnNewDocument", {"source": ERRORS}, page.session)
        out = {"direct": {}, "mounted": {}}
        for fragment in MALFORMED + ["no-such-question", "create-an-account"]:
            page.open(origin + "/privacy", ready="document.querySelector('.doc-updated')")
            page.open(origin + "/faq#" + fragment)
            time.sleep(0.3)
            out["direct"][fragment] = page.eval(PAGE_STATE)
        page.open(origin + "/faq")
        page.eval("document.getElementById('cookies-question').click(); return true;")
        page.eval("document.getElementById('faq-search-input').focus(); return true;")
        page.type("cookie")
        page.eval("document.getElementById('cookies-question').focus(); return true;")
        for fragment in MALFORMED + ["no-such-question"]:
            page.eval(f"location.hash = {fragment!r}; return true;")
            time.sleep(0.3)
            out["mounted"][fragment] = page.eval(PAGE_STATE)
        page.eval("location.hash = 'end-and-erase'; return true;")
        page.wait_for("document.activeElement && document.activeElement.id === 'end-and-erase-question'")
        page.eval("location.hash = 'usage-limits'; return true;")
        page.wait_for("document.activeElement && document.activeElement.id === 'usage-limits-title'")
        page.eval("history.back(); return true;")
        page.wait_for("document.activeElement && document.activeElement.id === 'end-and-erase-question'")
        out["back"] = page.eval(PAGE_STATE)
        page.eval("history.forward(); return true;")
        page.wait_for("document.activeElement && document.activeElement.id === 'usage-limits-title'")
        out["forward"] = page.eval(PAGE_STATE)
        out["thrown"] = [e["params"]["exceptionDetails"].get("text") for e in page.dt.events
                         if e.get("method") == "Runtime.exceptionThrown"]
        return out
    seen = run(browser, tmp_path_factory, check)
    shown = len([e for e in entries() if e[1] is None])
    for fragment, state in seen["direct"].items():
        assert state["faq"] and state["header"] and not state["failed"], fragment
        assert state["items"] == shown and state["open"] == [] and state["errors"] == [], fragment
        assert state["y"] == 0 and state["active"] == "BODY", fragment       # A fresh load, at the page's top.
    for fragment, state in seen["mounted"].items():
        assert state["faq"] and not state["failed"] and state["errors"] == [], fragment
        assert state["open"] == ["cookies"] and state["query"] == "cookie", fragment
        assert state["active"] == "cookies-question", fragment
    assert sorted(seen["back"]["open"]) == ["cookies", "end-and-erase"] and seen["back"]["query"] == ""
    assert seen["forward"]["active"] == "usage-limits-title" and seen["forward"]["errors"] == []
    assert seen["thrown"] == []


@WITHHELD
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


@WITHHELD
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


def test_no_site_page_links_to_the_withheld_faq(browser, tmp_path_factory):
    def check(page, origin):
        out = []
        for path, ready in (("/", "document.querySelector('[data-testid=\"section-hero\"]')"),
                            ("/privacy", "document.querySelector('.doc-updated')"),
                            ("/terms", "document.querySelector('.doc-updated')")):
            page.open(origin + path, ready=ready)
            out.append(page.eval("return document.querySelectorAll("
                                 "'a[href^=\"/faq\"], [data-testid=\"link-footer-faq\"]').length;"))
        return out
    # With every deployment mark, so the account and file entries are present too.
    assert run(browser, tmp_path_factory, check, marks=DEPLOYMENTS["files"]) == [0, 0, 0]


def test_faq_loads_nothing_on_other_pages(browser, tmp_path_factory):
    def check(page, origin):
        page.dt.call("Network.enable", {}, page.session)
        page.open(origin + "/", ready="document.querySelector('[data-testid=\"section-hero\"]')")
        time.sleep(1)
        return [e["params"]["request"]["url"] for e in page.dt.events if e.get("method") == "Network.requestWillBeSent"]
    requests = run(browser, tmp_path_factory, check)
    assert requests and not any("faq-page" in url for url in requests)
