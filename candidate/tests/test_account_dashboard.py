"""Phase 4C.3: the customer dashboard (today's responses, stored-file space, My Files tools, membership, sections).

Runs the built site against test_account_ui's deterministic fake API in the repository's isolated browser harness.
Every figure here is a synthetic test value (never real customer data); dates are relative to the moment the test
runs, so the expectations hold on any day. The browser's time zone is pinned to America/New_York by the fixture.
"""
from __future__ import annotations

import json
import time
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

import pytest

from test_account_ui import (  # noqa: F401  (browser_site and page are fixtures)
    DESKTOP, FREE_BILLING, NARROW, PHONE, PLAN_FACTS, USER_ID, api_calls, browser_site, contrasts, dashboard_state,
    device_scheme, no_overflow, open_tab, page,
)

NEW_YORK = ZoneInfo("America/New_York")
DASHBOARD_READY = "document.querySelector('[data-testid=\"account-email\"]')"


def iso(moment: datetime) -> str:
    return moment.astimezone(timezone.utc).isoformat(timespec="seconds")


def now() -> datetime:
    return datetime.now(timezone.utc)


def next_utc_midnight() -> datetime:
    today = now().replace(hour=0, minute=0, second=0, microsecond=0)
    return today + timedelta(days=1)


def reset_phrase(moment: datetime) -> str:
    """What the page says for a reset moment, computed independently in the browser's pinned time zone."""
    local, today = moment.astimezone(NEW_YORK), now().astimezone(NEW_YORK)
    hour = local.hour % 12 or 12
    clock = f"{hour}:{local.minute:02d} {'AM' if local.hour < 12 else 'PM'} {local.tzname()}"
    days = (local.date() - today.date()).days
    if days == 0:
        return f"today at {clock}"
    if days == 1:
        return f"tomorrow at {clock}"
    return f"on {local.strftime('%b')} {local.day} at {clock}"


def allowance(limit=50, used=12, reserved=0, remaining=None, resets=None):
    return {"date": now().date().isoformat(), "successful_chats": used, "request_chars": 0, "response_chars": 0,
            "allowance": {"limit": limit, "used": used, "reserved": reserved,
                          "remaining": limit - used - reserved if remaining is None else remaining,
                          "resets_at": iso(resets or next_utc_midnight())}}


MB = 1024 * 1024
STORAGE = {"used_bytes": 31 * MB, "limit_bytes": 250 * MB, "reserved_bytes": 0, "remaining_bytes": 219 * MB,
           "files_used": 6, "files_limit": 300, "files_reserved": 0, "files_remaining": 294}


def file(id_char, name, size, origin, created_days_ago, expires_in_days):
    created = now() - timedelta(days=created_days_ago)
    expires = now() + timedelta(days=expires_in_days)
    return {"id": id_char * 22, "filename": name, "media_type": "x", "size": size, "origin": origin,
            "created_at": iso(created), "expires_at": iso(expires), "parent_id": None, "available": expires_in_days > 0}


# Synthetic files: several types, both sources, one expired and one in its last days.
SYNTHETIC_FILES = [
    file("A", "Quarterly budget 2026.xlsx", 48_200, "generated", 2, 28),
    file("B", "Résumé – final.docx", 23_900, "uploaded", 9, 21),
    file("C", "launch-plan.pptx", 186_257, "generated", 1, 29),
    file("D", "notes.txt", 912, "uploaded", 40, -10),
    file("E", "Contract (signed).pdf", 1_480_000, "uploaded", 28, 2),
    file("F", "moodboard.png", 640_000, "uploaded", 5, 25),
]


def overview(page, plan_facts=None, **reset):
    page.site.api.reset(signed_in=True, **reset)
    if plan_facts is not None:
        page.site.api.override("GET", "/api/plan", 200, plan_facts)
    page.open("/account", ready=DASHBOARD_READY)


def usage_card(page):
    page.wait_for("!document.querySelector('[data-testid=\"summary-usage\"] .dash-usage-skeleton')")
    return page.eval("""const c = document.querySelector('[data-testid="summary-usage"]');
      const m = c.querySelector('[role="meter"]');
      return { text: c.innerText.replace(/\\s+/g, ' ').trim(),
               meter: m ? [m.getAttribute('aria-label'), m.getAttribute('aria-valuenow'), m.getAttribute('aria-valuemax'),
                           m.getAttribute('aria-valuetext'), m.dataset.tone] : null,
               reset: c.querySelector('[data-testid="usage-reset"]')?.innerText.trim() ?? null };""")


# --- today's responses ----------------------------------------------------------------------------------------------


def test_todays_responses_are_the_servers_figures_with_the_reset_in_local_time(page):
    resets = next_utc_midnight()
    overview(page, usage=allowance(limit=50, used=12, reserved=0))
    card = usage_card(page)
    assert card["text"].startswith("Today’s responses 38 responses left today")
    assert "12 used" in card["text"] and "50 a day" in card["text"] and "in progress" not in card["text"]
    assert card["meter"] == ["Today’s responses", "12", "50", "12 of 50 responses used today, 38 left", "normal"]
    assert card["reset"] == f"Resets {reset_phrase(resets)}"
    # Read for this account only: the request names it, as every account read does.
    (call,) = api_calls(page, "/api/account/usage")
    assert call["method"] == "GET" and call["expected"] == USER_ID and call["cookie"] is True


def test_requests_in_progress_are_shown_as_holding_allowance_not_as_used(page):
    overview(page, usage=allowance(limit=50, used=12, reserved=2))
    card = usage_card(page)
    assert "36 responses left today" in card["text"] and "2 in progress" in card["text"]
    assert card["meter"][3] == "12 of 50 responses used today, 2 in progress, 36 left"
    assert page.text("[data-testid='usage-reserved']") == \
        "2 requests in progress are temporarily holding part of today’s allowance."
    # The bar draws exactly the figures given: 12 and 2 of 50.
    widths = page.eval("""const m = document.querySelector('[data-testid="usage-meter"]').getBoundingClientRect().width;
      return ['.dash-meter-used', '.dash-meter-reserved'].map(s =>
        Math.round(document.querySelector('[data-testid="usage-meter"] ' + s).getBoundingClientRect().width / m * 100));""")
    assert widths == [24, 4]


def test_figures_are_never_recomputed_from_each_other(page):
    """The server is the authority: a `remaining` that is not limit - used - reserved is shown as given."""
    overview(page, usage=allowance(limit=50, used=10, reserved=0, remaining=7))
    assert "7 responses left today" in usage_card(page)["text"]


def test_a_used_allowance_says_when_more_are_available_and_mentions_premium_only_when_the_plan_facts_say_so(page):
    resets = next_utc_midnight()
    overview(page, plan_facts=PLAN_FACTS, usage=allowance(limit=20, used=20, reserved=0),   # free 20, premium 200
             billing=dict(FREE_BILLING))
    card = usage_card(page)
    assert card["meter"][4] == "out" and "0 responses left today" in card["text"]
    page.wait_for("document.querySelector('[data-testid=\"usage-out\"]')?.innerText.includes('Premium')")
    assert page.text("[data-testid='usage-out']") == (
        f"You’ve used today’s responses. More are available {reset_phrase(resets)}. "
        "Kalillac Premium includes 200 a day. Explore Kalillac Premium")
    # A Premium account, or no plan facts, is told only when more become available.
    page.site.api.reset(signed_in=True, tier="paid", usage=allowance(limit=200, used=200))
    page.open("/account", ready=DASHBOARD_READY)
    usage_card(page)
    assert "Premium includes" not in page.text("[data-testid='usage-out']")


def test_a_low_allowance_is_marked_by_text_and_tone(page):
    overview(page, usage=allowance(limit=50, used=42))
    card = usage_card(page)
    assert card["meter"][4] == "low" and "8 responses left today" in card["text"]


@pytest.mark.parametrize("reply,expected", [
    ((404, {"detail": "Not Found"}), "Details of your daily responses aren’t available here yet."),
    ((200, {"date": "2026-11-26", "successful_chats": 3, "request_chars": 1, "response_chars": 1}),
     "Details of your daily responses aren’t available here yet."),                     # the route without `allowance`
    ((200, {"allowance": None}), "Details of your daily responses aren’t available here yet."),
    ((200, {"allowance": {"limit": 50, "used": -1, "reserved": 0, "remaining": 51, "resets_at": "x"}}),
     "Today’s responses couldn’t be loaded. Try again"),
    ((503, {"error": "usage_unavailable"}), "Today’s responses couldn’t be loaded. Try again"),
])
def test_without_usable_figures_nothing_is_claimed(page, reply, expected):
    page.site.api.reset(signed_in=True)
    page.site.api.override("GET", "/api/account/usage", *reply)
    page.open("/account", ready=DASHBOARD_READY)
    text = usage_card(page)["text"]
    assert text == f"Today’s responses {expected}", text
    assert page.eval("return !!document.querySelector('[data-testid=\"summary-usage\"] [role=\"meter\"]');") is False


def test_try_again_reads_the_figures_again(page):
    page.site.api.reset(signed_in=True, usage=allowance(limit=50, used=5))
    page.site.api.override("GET", "/api/account/usage", 503, {"error": "usage_unavailable"})
    page.open("/account", ready=DASHBOARD_READY)
    page.wait_for("document.querySelector('[data-testid=\"button-retry-usage\"]')")
    page.click_selector("[data-testid='button-retry-usage']")
    page.wait_for("document.querySelector('[data-testid=\"usage-remaining\"]')")
    assert page.text("[data-testid='usage-remaining']") == "45"
    assert len(api_calls(page, "/api/account/usage")) == 2


def test_an_ended_session_while_reading_the_figures_returns_to_sign_in_for_the_same_section(page):
    # The session ends between the account check and the section reads (as in test_account_ui's expired session).
    page.site.api.reset(signed_in=True, usage=allowance())
    page.site.api.override("GET", "/api/account/me", 200, page.site.api.user())
    page.site.api.sessions.clear()
    page.open("/account/billing")
    page.wait_for("location.pathname === '/account/sign-in' && document.querySelector('[data-testid=\"account-notice\"]')")
    assert page.eval("return location.search;") == "?next=%2Faccount%2Fbilling"


def test_a_late_answer_for_an_earlier_context_is_never_shown(page):
    """Rule B (latest context): the figures asked for before the page re-confirmed the account arrive last and are
    dropped; only the current context's answer is shown."""
    page.site.api.reset(signed_in=True, usage=allowance(limit=50, used=30))
    stale = page.site.api.hold("GET", "/api/account/usage", response=(200, allowance(limit=50, used=1), {}))
    page.open("/account", ready=DASHBOARD_READY)
    assert stale.arrived.wait(10)
    # Back into view: the account is confirmed again and every section is read again for the new context.
    page.eval("""Object.defineProperty(document, 'visibilityState', { configurable: true, get: () => 'hidden' });
      document.dispatchEvent(new Event('visibilitychange'));
      Object.defineProperty(document, 'visibilityState', { configurable: true, get: () => 'visible' });
      document.dispatchEvent(new Event('visibilitychange')); return true;""")
    page.wait_for("document.querySelector('[data-testid=\"usage-remaining\"]')?.textContent === '20'")
    stale.release()
    time.sleep(0.8)
    assert page.text("[data-testid='usage-remaining']") == "20"
    assert len(api_calls(page, "/api/account/usage")) == 2


# --- membership -------------------------------------------------------------------------------------------------------


def paid(status="active", ending=False, days=10):
    return {"subscription_status": status, "cancel_at_period_end": ending,
            "current_period_end": iso(now() + timedelta(days=days, hours=2)), "portal_available": True}


def membership(page):
    page.wait_for("document.querySelector('[data-testid=\"membership-card\"] [data-testid=\"billing-section\"]')")
    page.wait_for("!document.querySelector('.dash-usage-skeleton')")   # The allowance follows the plan's answer.
    return page.eval("""return [...document.querySelectorAll('[data-testid="membership-facts"] > div')]
      .map(d => [d.querySelector('dt').innerText.trim(), d.querySelector('dd').innerText.trim()]);""")


def local_day(days_from_now, hours=2):
    moment = (now() + timedelta(days=days_from_now, hours=hours)).astimezone(NEW_YORK)
    return f"{moment.strftime('%B')} {moment.day}, {moment.year}"


def test_a_premium_membership_shows_its_state_and_automatic_renewal_once(page):
    overview(page, tier="paid", verification=True, billing=paid(days=10), usage=allowance(limit=200, used=3))
    page.wait_for("document.querySelector('[data-testid=\"summary-membership\"]')")
    assert page.text("[data-testid='summary-membership']") == f"Renews {local_day(10)}"
    assert page.text("[data-testid='account-plan']") == "Kalillac Premium"
    # The identity card states the plan once; the renewal is the plan card's (no second copy, no capsule).
    assert page.eval("return document.querySelector('[data-testid=\"account-identity\"]').innerText.includes('Renews');") is False
    open_tab(page, "subscription")
    facts = membership(page)
    # A renewing membership has a next renewal, not a countdown of "paid access left".
    assert facts == [["Status", "Active"], ["Next renewal", local_day(10)], ["Renewal", "Automatic"],
                     ["Daily responses", "200 a day"]], facts
    assert page.text("[data-testid='billing-period']") == (
        "Your membership renews automatically at the end of each billing period. To cancel it or update how you pay, "
        "use Manage billing.")
    assert page.eval("return document.querySelector('.dash-membership-tag');") is None
    # Existing billing management, unchanged; no purchase is offered to a member.
    assert page.eval("return document.querySelector('[data-testid=\"button-manage-billing\"]')?.innerText.trim();") == "Manage billing"
    assert page.eval("return document.querySelector('[data-testid=\"button-upgrade\"]');") is None


def test_a_membership_set_to_end_says_when_and_that_it_wont_renew(page):
    overview(page, tier="paid", billing=paid(ending=True, days=4))
    page.wait_for("document.querySelector('[data-testid=\"summary-membership\"]')")
    assert page.text("[data-testid='summary-membership']") == f"Premium until {local_day(4)}"
    open_tab(page, "subscription")
    assert membership(page)[:4] == [["Status", "Set to end"], ["Premium ends", local_day(4)], ["Renewal", "Off, won’t renew"],
                                    ["Premium left", "5 days"]]
    assert page.text("[data-testid='billing-period']") == (
        f"Renewal is off. Kalillac Premium stays available until {local_day(4)}; after that, this account uses the Free plan.")


def test_a_payment_problem_is_stated_and_never_called_active(page):
    overview(page, tier="paid", billing=paid(status="past_due", days=3))
    open_tab(page, "subscription")
    facts = dict(membership(page))
    assert facts["Status"] == "Payment overdue" and facts["Renewal"] == "Not scheduled" and "Current period ends" in facts
    assert "Premium left" not in facts and "Next renewal" not in facts
    assert page.text("[data-testid='billing-payment-problem']").startswith("Stripe couldn’t collect the last payment.")
    assert page.eval("return document.querySelector('[data-testid=\"summary-membership\"]');") is None
    assert page.eval("return document.querySelector('[data-testid=\"billing-period\"]');") is None


def test_a_free_plan_shows_its_daily_responses_and_the_way_to_upgrade(page):
    overview(page, verification=True, billing=dict(FREE_BILLING), usage=allowance(limit=20, used=4))
    open_tab(page, "subscription")
    assert membership(page) == [["Daily responses", "20 a day"]]
    assert page.text("[data-testid='membership-card'] .dash-membership-name") == "Free"
    assert page.eval("return document.querySelector('[data-testid=\"button-upgrade\"]')?.innerText.trim();") == \
        "Upgrade to Kalillac Premium"
    assert page.eval("return document.querySelector('[data-testid=\"link-compare-plans\"]').getAttribute('href');") == \
        "/account/premium"
    # No price anywhere: Stripe's checkout shows it.
    text = page.text("main").lower()
    for word in ("$", "€", "£", "per month", "/month", "price:"):
        assert word not in text, word


# --- stored-file space and My Files --------------------------------------------------------------------------------------


def open_my_files(page, files=SYNTHETIC_FILES, storage=STORAGE, **reset):
    page.site.files_mark = True
    page.site.api.reset(signed_in=True, files=files, storage=storage, **reset)
    page.open("/account/files", ready="document.querySelector('[data-testid=\"files-list\"], [data-testid=\"files-empty\"]')")
    page.wait_for("!document.querySelector('[data-testid=\"storage-summary\"][aria-busy]')")


def visible_names(page):
    return page.eval("return [...document.querySelectorAll('[data-testid=\"file-row\"] .acct-file-name')].map(e => e.textContent);")


def choose(page, testid, value):
    page.eval(f"""const s = document.querySelector('[data-testid="{testid}"]'); s.value = {json.dumps(value)};
      s.dispatchEvent(new Event('change', {{ bubbles: true }})); return true;""")


def search(page, text):
    page.eval("const i = document.querySelector('[data-testid=\"input-search-files\"]'); i.focus(); i.select(); return true;")
    page.dt.call("Input.insertText", {"text": text}, page.session)


def test_storage_is_the_file_stores_own_figures(page):
    open_my_files(page)
    assert page.text("[data-testid='storage-used']") == "31 MB of 250 MB used"
    assert page.eval("""const m = document.querySelector('[data-testid="storage-meter"]');
      return [m.getAttribute('role'), m.getAttribute('aria-valuetext')];""") == \
        ["meter", "31 MB of 250 MB used, 219 MB available"]
    assert "6 of 300 files" in page.text("[data-testid='storage-summary']")
    (call,) = api_calls(page, "/api/account/storage")
    assert call["expected"] == USER_ID
    # The listed files' sizes add up to about 2.3 MB: that sum is never shown as the total.
    assert "2.3 MB" not in page.text("main") and "2.2 MB" not in page.text("main")


def test_without_the_stores_figures_no_total_is_shown(page):
    open_my_files(page, storage=None)
    assert page.text("[data-testid='storage-unavailable']") == "Your storage totals aren’t available right now."
    assert page.eval("return !!document.querySelector('[data-testid=\"storage-meter\"]');") is False
    open_tab(page, "overview")
    card = page.text("[data-testid='summary-files']")
    assert card.startswith("My Files\n6 files") and " MB" not in card and " KB" not in card


def test_uploads_in_progress_and_a_full_store_are_explained(page):
    open_my_files(page, storage={**STORAGE, "reserved_bytes": 2 * MB, "files_reserved": 1, "remaining_bytes": 0,
                                 "used_bytes": 248 * MB})
    assert page.text("[data-testid='storage-reserved']") == "An upload in progress is holding 2.0 MB until it finishes."
    assert page.text("[data-testid='storage-full']") == "Your storage is full. Delete files you no longer need to make room."
    assert page.eval("return document.querySelector('[data-testid=\"storage-meter\"]').dataset.tone;") == "out"


def test_search_is_by_name_ignoring_case_and_accents_with_an_announced_count(page):
    open_my_files(page)
    assert page.text("[data-testid='files-count']") == "6 files"
    assert page.eval("return document.querySelector('[data-testid=\"files-count\"]').getAttribute('role');") == "status"
    assert page.eval("return document.querySelector('label[for=\"files-search\"]').textContent;") == "Search files by name"
    search(page, "RESUME")
    page.wait_for("document.querySelector('[data-testid=\"files-count\"]').textContent.startsWith('Showing')")
    assert visible_names(page) == ["Résumé – final.docx"]
    assert page.text("[data-testid='files-count']") == "Showing 1 of 6 files"
    search(page, "zz-nothing")
    page.wait_for("document.querySelector('[data-testid=\"files-no-results\"]')")
    assert page.text("[data-testid='files-no-results']") == (
        "No files match your search\nTry another name, or clear the search and filters to see all 6 files.\n"
        "Clear search and filters")
    assert page.eval("return document.querySelector('[data-testid=\"files-tools\"] .dash-search[data-active]') !== null;")
    page.click_selector("[data-testid='button-clear-file-filters-empty']")
    page.wait_for("document.querySelector('[data-testid=\"files-count\"]').textContent === '6 files'")
    assert page.eval("return [document.activeElement.id, document.activeElement.value];") == ["files-search", ""]
    assert api_calls(page, "/api/files") and len(api_calls(page, "/api/files")) == 1      # Searched in the page only.


@pytest.mark.parametrize("sort,expected", [
    ("newest", ["launch-plan.pptx", "Quarterly budget 2026.xlsx", "moodboard.png", "Résumé – final.docx",
                "Contract (signed).pdf", "notes.txt"]),
    ("oldest", ["notes.txt", "Contract (signed).pdf", "Résumé – final.docx", "moodboard.png",
                "Quarterly budget 2026.xlsx", "launch-plan.pptx"]),
    ("name", ["Contract (signed).pdf", "launch-plan.pptx", "moodboard.png", "notes.txt", "Quarterly budget 2026.xlsx",
              "Résumé – final.docx"]),
    ("largest", ["Contract (signed).pdf", "moodboard.png", "launch-plan.pptx", "Quarterly budget 2026.xlsx",
                 "Résumé – final.docx", "notes.txt"]),
    ("expiring", ["Contract (signed).pdf", "Résumé – final.docx", "moodboard.png", "Quarterly budget 2026.xlsx",
                  "launch-plan.pptx", "notes.txt"]),
])
def test_sorting(page, sort, expected):
    open_my_files(page)
    choose(page, "select-sort-files", sort)
    page.wait_for(f"document.querySelector('[data-testid=\"file-row\"] .acct-file-name').textContent === {json.dumps(expected[0])}")
    assert visible_names(page) == expected


def test_filters_offer_only_the_types_present_and_combine(page):
    open_my_files(page)
    options = page.eval("return [...document.querySelectorAll('[data-testid=\"select-type-files\"] option')].map(o => o.textContent);")
    assert options == ["All types", "Documents (1)", "Spreadsheets and data (1)", "Presentations (1)", "PDFs (1)",
                       "Images (1)", "Text files (1)"]
    choose(page, "select-type-files", "pdf")
    page.wait_for("document.querySelector('[data-testid=\"files-count\"]').textContent === 'Showing 1 of 6 files · 1 filter on'")
    assert visible_names(page) == ["Contract (signed).pdf"]
    choose(page, "select-type-files", "all")
    choose(page, "select-state-files", "expired")
    page.wait_for("document.querySelector('[data-testid=\"files-count\"]').textContent === 'Showing 1 of 6 files · 1 filter on'")
    assert visible_names(page) == ["notes.txt"]
    choose(page, "select-state-files", "available")
    choose(page, "select-origin-files", "generated")
    page.wait_for("document.querySelector('[data-testid=\"files-count\"]').textContent === 'Showing 2 of 6 files · 2 filters on'")
    assert sorted(visible_names(page)) == ["Quarterly budget 2026.xlsx", "launch-plan.pptx"]
    choose(page, "select-type-files", "image")
    page.wait_for("document.querySelector('[data-testid=\"files-no-results\"]')")
    assert page.text("[data-testid='files-no-results'] .acct-empty-title") == "No files match these filters"


def test_each_row_names_the_file_in_full_with_its_source_dates_and_last_days(page):
    long_name = "a-very-long-file-name-without-any-spaces-" * 3 + "final.docx"
    open_my_files(page, files=[file("G", long_name, 5000, "uploaded", 3, 20), *SYNTHETIC_FILES])
    rows = page.eval(r"""return [...document.querySelectorAll('[data-testid="file-row"]')].map(r => ({
        name: r.querySelector('.acct-file-name').textContent, title: r.querySelector('.acct-file-name').title,
        text: r.innerText.replace(/\s+/g, ' ').trim(), fits: r.querySelector('.acct-file-name').scrollWidth <= r.querySelector('.acct-file-name').clientWidth + 1,
        download: r.querySelector('[data-testid="link-download-file"]')?.getAttribute('aria-label') ?? null }));""")
    longest = next(r for r in rows if r["name"] == long_name)
    assert longest["title"] == long_name and longest["fits"] and longest["download"] == f"Download {long_name}"
    contract = next(r for r in rows if r["name"] == "Contract (signed).pdf")
    assert "PDF document" in contract["text"] and "Attached by you" in contract["text"]
    assert "days left to download" in contract["text"] or "Last day to download" in contract["text"]
    plan = next(r for r in rows if r["name"] == "launch-plan.pptx")
    assert "Created by Kalillac" in plan["text"] and "Added " in plan["text"]
    expired = next(r for r in rows if r["name"] == "notes.txt")
    assert "Expired, no longer downloadable" in expired["text"] and expired["download"] is None


def test_deleting_a_file_reads_the_stores_figures_again(page):
    open_my_files(page)
    page.site.api.storage = {**STORAGE, "used_bytes": 30 * MB, "remaining_bytes": 220 * MB, "files_used": 5,
                             "files_remaining": 295}
    page.click_selector("[data-testid='file-row'] [data-testid='button-delete-file']")
    page.wait_for("document.querySelector('[data-testid=\"dialog-delete-file\"]').open")
    page.click_selector("[data-testid='button-confirm-delete-file']")
    page.wait_for("document.querySelector('[data-testid=\"storage-used\"]')?.innerText === '30 MB of 250 MB used'")
    assert len(api_calls(page, "/api/account/storage")) == 2
    assert page.text("[data-testid='files-count']") == "5 files"


@pytest.mark.parametrize("size", [PHONE, NARROW])
def test_the_file_tools_fit_a_phone_with_full_size_controls(page, size):
    page.resize(size, True)
    try:
        open_my_files(page)
        assert no_overflow(page)
        small = page.eval("""return [...document.querySelectorAll('[data-testid="files-section"] input, [data-testid="files-section"] select, [data-testid="files-section"] button, [data-testid="files-section"] a')]
          .filter(e => e.offsetParent !== null).map(e => [e.dataset.testid || e.id, Math.round(e.getBoundingClientRect().height)])
          .filter(([, h]) => h < 44);""")
        assert small == [], small
    finally:
        page.resize(DESKTOP, False)


# --- personalization and privacy -----------------------------------------------------------------------------------------


def test_the_display_name_can_be_changed_from_personalization(page):
    page.site.api.reset(signed_in=True, display_name="NovaRaven")
    page.open("/account/personalization",
              ready="document.querySelector('[data-testid=\"button-edit-display-name\"]')?.offsetParent")
    assert page.text("[data-testid='personalization-display-name']") == "NovaRaven"
    page.click_selector("[data-testid='button-edit-display-name']")
    page.wait_for("document.querySelector('[data-testid=\"profile-dialog\"]').open")
    page.key("Escape", "Escape", 27)
    page.wait_for("!document.querySelector('[data-testid=\"profile-dialog\"]').open")
    page.wait_for("document.activeElement?.dataset.testid === 'button-edit-display-name'")   # Back where it was opened.
    page.click_selector("[data-testid='button-edit-display-name']")
    page.wait_for("document.activeElement === document.querySelector('[data-testid=\"input-display-name\"]')")
    page.eval("document.querySelector('[data-testid=\"input-display-name\"]').select(); return true;")
    page.dt.call("Input.insertText", {"text": "Copper Bear"}, page.session)
    page.click_selector("[data-testid='button-save-profile']")
    page.wait_for("document.querySelector('[data-testid=\"account-panel-personalization\"] [data-testid=\"account-notice\"]')")
    assert page.text("[data-testid='account-panel-personalization'] [data-testid='account-notice']") == \
        "Profile updated\nKalillac will greet you as Copper Bear."
    assert page.text("[data-testid='personalization-display-name']") == "Copper Bear"
    assert page.text("[data-testid='account-greeting']") == "Hey there, Copper Bear!"
    assert [c["body"] for c in api_calls(page, "/api/account/profile")] == [{"display_name": "Copper Bear"}]


def test_privacy_and_data_states_only_what_is_established(page):
    page.site.files_mark = True
    page.site.api.override("GET", "/api/plan", 200, PLAN_FACTS)
    page.site.api.reset(signed_in=True, security=True, files=[])
    page.site.api.override("GET", "/api/plan", 200, PLAN_FACTS)
    page.open("/account/privacy", ready="document.querySelector('[data-testid=\"deletion-section\"]')?.offsetParent")
    page.wait_for("document.querySelector('[data-testid=\"privacy-files\"]').innerText.includes('30 days')")
    text = page.text("[data-testid='account-panel-privacy']")
    assert "Each file stays available for 30 days after it’s stored. You can delete any of them sooner." in text
    assert "A Light or Dark appearance is kept in this browser only, not in your account." in text
    kept = page.eval("return [...document.querySelectorAll('[data-testid=\"privacy-kept\"] li')].map(l => l.textContent);")
    assert kept == ["Your sign-in email, display name and preferences",
                    "Your plan and its billing status (payments are handled by Stripe)",
                    "Files you attach and documents Kalillac creates, for 30 days each",
                    "Conversations you keep in My Spaces"], kept
    assert "Temporary chats aren’t saved to your account." in text
    lowered = text.lower()
    for claim in ("encrypt", "export", "download your data", "never shared", "anonymous"):
        assert claim not in lowered, claim
    # The note that repeated under every section is gone; its facts live here.
    assert page.eval("return document.querySelector('.dash-note');") is None
    links = page.eval("return [...document.querySelectorAll('[data-testid=\"account-panel-privacy\"] a')]"
                      ".map(a => a.getAttribute('href'));")
    assert links == ["/account/files", "/account/personalization"]


# --- appearance and contrast ---------------------------------------------------------------------------------------------


@pytest.mark.parametrize("appearance", ["light", "dark"])
def test_the_new_dashboard_text_has_contrast_in_both_appearances(page, appearance):
    """A spot check on flat surfaces (text on the navy and gradient cards is measured from pixels in the review)."""
    device_scheme(page, appearance)
    try:
        page.site.files_mark = True
        page.site.api.reset(signed_in=True, files=SYNTHETIC_FILES, storage=STORAGE, usage=allowance(limit=50, used=12, reserved=1),
                            billing=dict(FREE_BILLING), verification=True)
        page.open("/account", ready=DASHBOARD_READY)
        usage_card(page)
        cards = contrasts(page, [".dash-card-label", ".dash-card-value", ".dash-card-meta", ".dash-card-link",
                                 ".dash-usage-figure span", ".dash-usage-legend li", ".dash-usage-reset", ".dash-usage-note",
                                 ".dash-tab-label", ".dash-meter-caption span", ".dash-nav-chat"])
        assert len(cards) >= 15 and all(ratio >= 4.5 for _, ratio in cards), cards
        open_tab(page, "files")
        files = contrasts(page, [".dash-section-title", ".dash-section-lede", ".dash-storage-used", ".dash-storage-meta",
                                 ".dash-select label", ".dash-files-count", ".acct-file-name", ".acct-file-meta span",
                                 ".dash-status", ".dash-storage-note"])
        assert len(files) >= 15 and all(ratio >= 4.5 for _, ratio in files), files
        open_tab(page, "subscription")
        plan = contrasts(page, [".dash-membership-kicker", ".dash-membership-name", ".dash-membership-facts dt",
                                ".dash-membership-facts dd", ".dash-membership .acct-section-text"])
        assert len(plan) >= 5 and all(ratio >= 4.5 for _, ratio in plan), plan
    finally:
        device_scheme(page, "light")


# --- navigation and focus (audit AX-08, where it concerns the account pages) ----------------------------------------


def test_the_account_pages_offer_a_skip_link_that_changes_no_address(page):
    page.site.api.reset(signed_in=True)
    page.open("/account/security", ready="document.querySelector('[data-testid=\"button-sign-out\"]')?.offsetParent")
    page.eval("document.activeElement?.blur(); window.scrollTo(0, 0); return true;")
    page.key("Tab", "Tab", 9)
    link = page.eval("""const a = document.activeElement, r = a.getBoundingClientRect();
      return [a.dataset.testid, a.textContent, r.top >= 0 && r.bottom <= innerHeight, Math.round(r.height)];""")
    assert link == ["link-skip-to-content", "Skip to main content", True, 44], link
    page.key("Enter", "Enter", 13, text="\r")
    assert page.eval("return [document.activeElement.tagName, document.activeElement.id, location.pathname + location.search + location.hash];") \
        == ["MAIN", "main", "/account/security"]
    # The next Tab continues inside the page's main content, not in the header.
    page.key("Tab", "Tab", 9)
    assert page.eval("return !!document.activeElement.closest('main') && !document.activeElement.closest('header');")


def test_privacy_reached_from_an_account_page_starts_reading_at_its_heading(page):
    page.open("/account/sign-in", ready="document.querySelector('main form')")
    page.click_selector("[data-testid='link-footer-privacy']")
    page.wait_for("location.pathname === '/privacy' && document.querySelector('h1.doc-title')")
    page.wait_for("document.activeElement === document.querySelector('h1.doc-title')")
    # A page opened directly keeps the browser's own initial focus.
    page.open("/terms", ready="document.querySelector('h1.doc-title')")
    time.sleep(0.3)
    assert page.eval("return document.activeElement === document.body;") is True


def test_a_dashboard_keeps_at_most_four_account_reads_in_flight(page):
    """Over HTTP/1.1 a browser allows a host six connections, shared by every window: the dashboard asks for today's
    responses only once its plan has answered, and for the stored-file space once its file list has, so it never holds
    more than the four reads the accepted dashboard made at once."""
    page.site.files_mark = True
    page.site.api.reset(signed_in=True, files=SYNTHETIC_FILES, storage=STORAGE, usage=allowance())
    plan = page.site.api.hold("GET", "/api/account/entitlements")
    files = page.site.api.hold("GET", "/api/files")
    page.open("/account", ready=DASHBOARD_READY)
    assert plan.arrived.wait(10) and files.arrived.wait(10)
    time.sleep(0.8)
    assert api_calls(page, "/api/account/usage") == [] and api_calls(page, "/api/account/storage") == []
    plan.release()
    page.wait_for("document.querySelector('[data-testid=\"usage-remaining\"]')")
    assert api_calls(page, "/api/account/storage") == []
    files.release()
    page.wait_for("document.querySelector('[data-testid=\"summary-files\"] [role=\"meter\"]')")
    assert [len(api_calls(page, p)) for p in ("/api/account/usage", "/api/account/storage")] == [1, 1]


# --- the accounting workstream's contract (feat/phase4c3-customer-accounting 59d819c, read-only) ----------------------


def test_a_deployment_that_enforces_no_daily_allowance_says_so_without_a_figure(page):
    overview(page, usage={"usage": {"date": "2026-11-26", "successful_chats": 4, "request_chars": 1, "response_chars": 1},
                          "allowance": None, "allowance_status": "not_enforced"})
    card = usage_card(page)
    assert card["text"] == "Today’s responses No daily limit No daily response limit applies to your account right now."
    assert card["meter"] is None and card["reset"] is None


def test_expired_files_that_still_count_are_stated_from_the_stores_own_figures(page):
    open_my_files(page, storage={**STORAGE, "status": "active", "expired_bytes": 3 * MB, "expired_files": 2,
                                 "can_add": True})
    assert page.text("[data-testid='storage-expired']") == (
        "This includes 3.0 MB in 2 expired files, which still count until they’re cleared away. "
        "Deleting them frees the space now.")


def test_without_the_figures_no_expired_note_is_guessed(page):
    open_my_files(page)                                            # STORAGE carries no expired figures.
    assert page.eval("return !!document.querySelector('[data-testid=\"storage-expired\"]');") is False


def test_a_deployment_without_file_storage_shows_no_storage(page):
    not_offered = {"status": "not_offered", **{key: None for key in STORAGE}, "expired_files": None,
                   "expired_bytes": None, "can_add": False}
    open_my_files(page, storage=not_offered)
    assert page.text("[data-testid='storage-unavailable']") == "Your storage totals aren’t available right now."
    assert page.eval("return !!document.querySelector('[data-testid=\"button-retry-storage\"]');") is False


# --- preferences (Phase 4C.3 integration): default reasoning and response length ------------------------------------

MODES_FREE = {"modes": ["quick", "balanced"], "default": "balanced", "premium": ["deep"]}
MODES_PAID = {"modes": ["quick", "balanced", "deep"], "default": "balanced", "premium": []}
STANDARD = {"reasoning_mode": None, "response_length": "standard"}


def personalization(page, preferences=STANDARD, modes=MODES_FREE, **reset):
    page.site.api.reset(signed_in=True, preferences=preferences, **reset)
    if modes is not None:
        page.site.api.override("GET", "/api/chat/reasoning-modes", 200, modes)
    page.open("/account/personalization",
              ready="document.querySelector('[data-testid=\"length-preference\"]')?.offsetParent")


def choices(page, testid):
    return page.eval(f"""return [...document.querySelectorAll('[data-testid="{testid}"] [role="radio"]')].map(r => [
        r.dataset.testid.replace('{testid}-', ''), r.getAttribute('aria-checked'), r.getAttribute('aria-disabled'),
        r.tabIndex, r.querySelector('.dash-choice-tag')?.textContent ?? null]);""")


def test_the_preferences_come_from_the_account_read_and_the_offer_is_asked_only_when_shown(page):
    page.site.api.reset(signed_in=True, preferences={"reasoning_mode": "quick", "response_length": "detailed"})
    page.site.api.override("GET", "/api/chat/reasoning-modes", 200, MODES_FREE)
    page.open("/account", ready=DASHBOARD_READY)
    page.wait_for("document.querySelector('[data-testid=\"summary-personalization-meta\"]')")
    assert page.text("[data-testid='summary-personalization-meta']").startswith("Detailed responses.")
    time.sleep(0.5)
    assert api_calls(page, "/api/chat/reasoning-modes") == []          # Not on the overview: no extra request.
    open_tab(page, "personalization")
    page.wait_for("document.querySelector('[data-testid=\"choice-reasoning\"]')")
    (call,) = api_calls(page, "/api/chat/reasoning-modes")
    assert call["expected"] == USER_ID                                 # Asked for this account only.
    assert choices(page, "choice-reasoning") == [["null", "false", None, -1, None], ["quick", "true", None, 0, None],
                                                 ["balanced", "false", None, -1, None], ["deep", "false", "true", -1, "Premium"]]
    assert choices(page, "choice-length") == [["concise", "false", None, -1, None], ["standard", "false", None, -1, None],
                                              ["detailed", "true", None, 0, None]]


def test_a_choice_is_shown_at_once_and_saved_once_after_a_pause(page):
    personalization(page)
    page.eval("document.querySelector('[data-testid=\"choice-length-standard\"]').focus(); return true;")
    page.key("ArrowLeft", "ArrowLeft", 37)                              # Standard -> Concise
    page.key("ArrowRight", "ArrowRight", 39)                            # -> Standard
    page.key("ArrowRight", "ArrowRight", 39)                            # -> Detailed
    assert choices(page, "choice-length")[2][1] == "true"               # Shown at once.
    assert page.eval("return document.activeElement.dataset.testid;") == "choice-length-detailed"
    page.wait_for("document.querySelector('[data-testid=\"length-preference-status\"]').textContent === 'Saved.'")
    assert page.site.api.preference_puts == [{"response_length": "detailed"}]       # One save, not three.
    (put,) = api_calls(page, "/api/account/preferences")
    assert put["method"] == "PUT" and put["expected"] == USER_ID and put["content_type"] == "application/json"
    page.dt.call("Page.reload", {}, page.session)                       # Kept by the server, not this page.
    page.wait_for("document.querySelector('[data-testid=\"choice-length-detailed\"]')?.getAttribute('aria-checked') === 'true'")


def test_a_mode_the_plan_does_not_include_cannot_be_chosen(page):
    personalization(page)
    page.wait_for("document.querySelector('[data-testid=\"choice-reasoning\"]')")
    page.click_selector("[data-testid='choice-reasoning-deep']")
    time.sleep(0.9)
    assert page.site.api.preference_puts == [] and choices(page, "choice-reasoning")[3][1] == "false"
    page.click_selector("[data-testid='choice-reasoning-quick']")
    page.wait_for("document.querySelector('[data-testid=\"reasoning-preference-status\"]').textContent === 'Saved.'")
    assert page.site.api.preferences["reasoning_mode"] == "quick"


def test_a_saved_mode_the_plan_no_longer_includes_is_stated_and_never_shown_as_chosen(page):
    personalization(page, preferences={"reasoning_mode": "deep", "response_length": "standard"})
    page.wait_for("document.querySelector('[data-testid=\"reasoning-preference-lapsed\"]')")
    assert page.text("[data-testid='reasoning-preference-lapsed']") == (
        "Deep isn’t available on your current plan\nNew conversations start with Balanced instead. "
        "Your choice is kept for when it’s available again, or you can choose another.")
    assert [c[1] for c in choices(page, "choice-reasoning")] == ["true", "false", "false", "false"]


def test_a_refused_save_puts_the_stored_value_back_and_says_why(page):
    personalization(page)
    page.site.api.override("PUT", "/api/account/preferences", 503, {"error": "account_unavailable"})
    page.click_selector("[data-testid='choice-length-concise']")
    page.wait_for("document.querySelector('[data-testid=\"length-preference\"] [data-testid=\"account-notice\"]')")
    assert page.text("[data-testid='length-preference'] [data-testid='account-notice']") == (
        "Your preference couldn’t be saved\nCheck your connection, then try again.")
    assert [c[1] for c in choices(page, "choice-length")] == ["false", "true", "false"]
    assert page.site.api.preferences["response_length"] == "standard"


def test_an_ended_session_while_saving_returns_to_sign_in_for_personalization(page):
    personalization(page)
    page.site.api.sessions.clear()
    page.click_selector("[data-testid='choice-length-concise']")
    page.wait_for("location.pathname === '/account/sign-in'")
    assert page.eval("return location.search;") == "?next=%2Faccount%2Fpersonalization"


def test_without_reasoning_modes_only_the_response_length_is_offered(page):
    personalization(page, modes=None)                                   # The fake answers 404: modes are off.
    page.wait_for("!document.querySelector('[data-testid=\"reasoning-preference\"] .acct-quiet')")
    time.sleep(0.3)
    assert page.eval("return !!document.querySelector('[data-testid=\"reasoning-preference\"]');") is False
    assert page.eval("return !!document.querySelector('[data-testid=\"length-preference\"]');") is True


def test_a_server_without_preferences_shows_no_preference_controls(page):
    page.site.api.reset(signed_in=True)                                 # /me reports no preferences.
    page.open("/account/personalization", ready="document.querySelector('[data-testid=\"appearance-section\"]')?.offsetParent")
    time.sleep(0.3)
    assert page.eval("return !!document.querySelector('[data-testid=\"length-preference\"], [data-testid=\"reasoning-preference\"]');") is False


# --- the accounting routes' refusal statuses and can_add (Phase 4C.3 integration) ------------------------------------

def test_a_usage_refusal_for_the_accounts_state_shows_no_figure_and_no_retry(page):
    """A quarantined account: usage answers 403 (its state refuses it). Nothing to retry, nothing claimed."""
    page.site.api.reset(signed_in=True)
    page.site.api.override("GET", "/api/account/usage", 403, {"error": "account_unavailable"})
    page.open("/account", ready=DASHBOARD_READY)
    assert usage_card(page)["text"] == "Today’s responses Details of your daily responses aren’t available here yet."
    assert page.eval("return !!document.querySelector('[data-testid=\"button-retry-usage\"]');") is False


def test_a_storage_refusal_as_signed_out_returns_to_sign_in_for_my_files(page):
    """With files on, the storage route answers every refusal as not signed in (401), as GET /api/files does."""
    page.site.files_mark = True
    page.site.api.reset(signed_in=True, files=SYNTHETIC_FILES, storage=STORAGE)
    page.site.api.override("GET", "/api/account/me", 200, page.site.api.user())
    page.site.api.sessions.clear()                     # Ended after the account check: every read answers 401.
    page.open("/account/files")
    page.wait_for("location.pathname === '/account/sign-in'")
    assert page.eval("return location.search;") == "?next=%2Faccount%2Ffiles"


@pytest.mark.parametrize("plan_files_tier,expected", [
    ("paid", "Adding new files is part of Kalillac Premium. You can still download and delete the files you have."),
    (None, "Adding new files isn’t available to this account right now. You can still download and delete the files you have."),
])
def test_can_add_false_is_stated_from_the_servers_own_answer(page, plan_files_tier, expected):
    facts = json.loads(json.dumps(PLAN_FACTS))
    if plan_files_tier is None:
        facts.pop("files")
    page.site.files_mark = True
    page.site.api.reset(signed_in=True, files=SYNTHETIC_FILES, storage={**STORAGE, "status": "active", "can_add": False})
    page.site.api.override("GET", "/api/plan", 200, facts)       # After the reset, which clears overrides.
    page.open("/account/files", ready="document.querySelector('[data-testid=\"storage-cannot-add\"]')")
    page.wait_for("document.querySelector('[data-testid=\"storage-cannot-add\"]').textContent.includes('Adding new files')")
    if plan_files_tier == "paid":
        page.wait_for("document.querySelector('[data-testid=\"storage-cannot-add\"]').textContent.includes('Premium')")
    assert page.text("[data-testid='storage-cannot-add']") == expected


def test_can_add_false_shows_no_quota_or_space_available(page):
    """2026-12-05: an account that may not add files (a Free account where files need Premium, or a former Premium
    account) is offered no space: its stored total only, no meter, nothing "available", and its files stay listed to
    download and delete. The overview's card says the same."""
    page.site.files_mark = True
    page.site.api.reset(signed_in=True, files=SYNTHETIC_FILES, storage={**STORAGE, "status": "active", "can_add": False})
    page.site.api.override("GET", "/api/plan", 200, PLAN_FACTS)
    page.open("/account/files", ready="document.querySelector('[data-testid=\"storage-cannot-add\"]')")
    assert page.text("[data-testid='storage-used']") == "31 MB stored"
    assert "available" not in page.text("[data-testid='storage-summary']").replace("You can still download", "")
    assert page.eval("return !!document.querySelector('[data-testid=\"storage-meter\"]');") is False
    assert page.eval("return document.querySelectorAll('[data-testid=\"file-row\"]').length;") == len(SYNTHETIC_FILES)
    assert page.eval("return document.querySelectorAll('[data-testid=\"button-delete-file\"]').length;") == len(SYNTHETIC_FILES)
    assert page.eval("return document.querySelector('[data-testid=\"link-storage-premium\"]')?.getAttribute('href');") == "/account/premium"
    open_tab(page, "overview")
    page.wait_for("document.querySelector('[data-testid=\"summary-files-cannot-add\"]')")
    assert page.text("[data-testid='summary-files-cannot-add']") == "31 MB stored. Adding files is part of Kalillac Premium."
    assert page.eval("return !!document.querySelector('[data-testid=\"summary-files\"] [role=\"meter\"]');") is False
    assert "250 MB" not in page.text("[data-testid='summary-files']")


def test_an_empty_account_that_cannot_add_files_is_not_invited_to_attach_any(page):
    page.site.files_mark = True
    page.site.api.reset(signed_in=True, files=[], storage={**STORAGE, "used_bytes": 0, "remaining_bytes": 250 * MB, "files_used": 0,
                                                            "files_remaining": 300, "status": "active", "can_add": False})
    page.site.api.override("GET", "/api/plan", 200, PLAN_FACTS)
    page.open("/account/files", ready="document.querySelector('[data-testid=\"files-empty-cannot-add\"]')")
    assert page.text("[data-testid='storage-used']") == "No files stored"
    assert page.text("[data-testid='files-empty-cannot-add']") == (
        "Attaching files to a message and having Kalillac create documents are part of Kalillac Premium.")
    assert page.text("[data-testid='storage-cannot-add']") == "Adding new files is part of Kalillac Premium."
    assert "250 MB" not in page.text("[data-testid='files-section']")


def test_can_add_true_or_unstated_says_nothing(page):
    open_my_files(page, storage={**STORAGE, "status": "active", "can_add": True})
    assert page.eval("return !!document.querySelector('[data-testid=\"storage-cannot-add\"]');") is False


# --- Phase 4C.3 visual and usability refinement ----------------------------------------------------------------------------

TABLET_SIZE = (768, 1024)
SECTION_TABS = ["overview", "personalization", "files", "subscription", "privacy", "security"]


@pytest.mark.parametrize("size", [NARROW, PHONE, TABLET_SIZE])
def test_every_account_section_and_the_way_back_to_the_chat_are_in_view_on_phones_and_tablets(page, size):
    """Six sections as a grid of links (never a sideways strip with some out of view), each a full touch target, and
    the chat one tap away."""
    page.resize(size, True)
    try:
        page.site.files_mark = True
        page.site.api.reset(signed_in=True, security=True, files=SYNTHETIC_FILES, storage=STORAGE)
        page.open("/account", ready="document.querySelector('[data-testid=\"account-tab-privacy\"]')")
        tabs = []
        # Each section in turn is the current one (its label is then bold, so widest): every label stays inside its
        # link's border, never across it.
        for current in SECTION_TABS:
            if current != "overview":
                open_tab(page, current)
            tabs += page.eval("""return [...document.querySelectorAll('.dash-tabs .dash-tab')].map(t => {
                const r = t.getBoundingClientRect(), l = t.querySelector('.dash-tab-label').getBoundingClientRect();
                const b = parseFloat(getComputedStyle(t).borderLeftWidth) || 0;
                return [t.dataset.testid, r.left >= 0 && r.right <= innerWidth, Math.round(r.height) >= 44,
                        l.left >= r.left + b + 1 && l.right <= r.right - b - 1]; });""")
        tabs = tabs[:6] if all(t[1] and t[2] and t[3] for t in tabs) else tabs
        assert [t[0] for t in tabs] == [f"account-tab-{s}" for s in SECTION_TABS], tabs
        assert all(t[1] and t[2] and t[3] for t in tabs), tabs
        strip = page.eval("const l = document.querySelector('.dash-tabs'); return l.scrollWidth <= l.clientWidth + 1;")
        assert strip is True
        chat = page.eval("""const a = document.querySelector('[data-testid="link-dashboard-chat"]'), r = a.getBoundingClientRect();
            return [a.getAttribute('href'), a.textContent.trim(), r.top < innerHeight, Math.round(r.height) >= 44];""")
        assert chat == ["/app/", "Back to chat", True, True], chat
        assert no_overflow(page)
    finally:
        page.resize(DESKTOP, False)


def test_at_320_pixels_no_file_fact_is_cut_off(page):
    long_name = "Sales pipeline Q4 – regional breakdown with forecast assumptions.csv"
    page.resize(NARROW, True)
    try:
        open_my_files(page, files=[file("H", long_name, 33_100, "uploaded", 12, 18), *SYNTHETIC_FILES])
        clipped = page.eval("""const out = [];
          for (const row of document.querySelectorAll('[data-testid="file-row"]')) {
            const box = row.getBoundingClientRect();
            for (const el of row.querySelectorAll('.acct-file-name, .acct-file-meta > span')) {
              const r = el.getBoundingClientRect();
              if (r.right > box.right + 0.5 || el.scrollWidth > el.clientWidth + 1) out.push(el.textContent);
            }
          }
          return out;""")
        assert clipped == [], clipped
        texts = page.eval("return document.querySelector('[data-testid=\"files-list\"]').innerText;")
        assert "Expired, no longer downloadable" in texts and "Available until" in texts
        assert no_overflow(page)
    finally:
        page.resize(DESKTOP, False)


def test_a_long_email_wraps_only_at_its_separators_and_keeps_its_exact_text(page):
    page.resize(NARROW, True)
    try:
        page.site.api.reset(signed_in=True)
        page.open("/account", ready=DASHBOARD_READY)
        email = page.eval("""const e = document.querySelector('[data-testid="account-email"]');
          return [e.textContent, e.querySelectorAll('wbr').length];""")
        assert email[0] == "member@example.com" and email[1] >= 2, email
        assert no_overflow(page)
    finally:
        page.resize(DESKTOP, False)


def test_an_active_search_or_filter_is_marked_on_its_control_and_counted(page):
    open_my_files(page)
    assert page.eval("return document.querySelectorAll('.dash-files-tools [data-active]').length;") == 0
    choose(page, "select-type-files", "pdf")
    page.wait_for("document.querySelector('[data-testid=\"files-filter-state\"]')")
    assert page.text("[data-testid='files-count']") == "Showing 1 of 6 files · 1 filter on"
    marked = page.eval("""return [...document.querySelectorAll('.dash-files-tools [data-active]')]
      .map(e => e.querySelector('select, input').id);""")
    assert marked == ["files-type"], marked
    # The marked control's border differs from an unmarked one's once its short colour transition has ended.
    page.wait_for("getComputedStyle(document.querySelector('#files-type')).borderTopColor"
                  " !== getComputedStyle(document.querySelector('#files-sort')).borderTopColor")
    choose(page, "select-state-files", "expired")
    page.wait_for("document.querySelector('[data-testid=\"files-no-results\"]')")
    assert page.text("[data-testid='files-count']") == "Showing 0 of 6 files · 2 filters on"
    page.click_selector("[data-testid='button-clear-file-filters-empty']")
    page.wait_for("document.querySelector('[data-testid=\"files-count\"]').textContent === '6 files'")
    assert page.eval("return document.querySelectorAll('.dash-files-tools [data-active]').length;") == 0


def test_on_a_phone_sort_and_filter_fold_behind_one_button_and_open_while_a_filter_is_on(page):
    page.resize(PHONE, True)
    try:
        open_my_files(page)
        shown = "return getComputedStyle(document.querySelector('#files-filters')).display !== 'none';"
        assert page.eval(shown) is False
        assert page.eval("return document.querySelector('[data-testid=\"button-files-filters\"]').getAttribute('aria-expanded');") == "false"
        page.click_selector("[data-testid='button-files-filters']")
        page.wait_for("getComputedStyle(document.querySelector('#files-filters')).display !== 'none'")
        page.click_selector("[data-testid='button-files-filters']")
        page.wait_for("getComputedStyle(document.querySelector('#files-filters')).display === 'none'")
        choose(page, "select-type-files", "pdf")
        page.wait_for("getComputedStyle(document.querySelector('#files-filters')).display !== 'none'")
        assert page.text("[data-testid='button-files-filters']") == "Sort and filter (1 filter on)"
    finally:
        page.resize(DESKTOP, False)


def test_a_difference_between_the_list_and_the_storage_count_is_explained_from_the_servers_figures(page):
    open_my_files(page, storage={**STORAGE, "files_used": 7})          # Six files listed.
    assert page.text("[data-testid='storage-count-difference']").startswith(
        "Your storage counts 7 files and this list shows 6.")
    open_my_files(page, storage={**STORAGE, "files_used": 6})
    assert page.eval("return document.querySelector('[data-testid=\"storage-count-difference\"]');") is None


def test_unavailable_storage_totals_are_stated_on_the_overview_too(page):
    page.site.files_mark = True
    page.site.api.reset(signed_in=True, files=SYNTHETIC_FILES, storage=STORAGE)
    page.site.api.override("GET", "/api/account/storage", 503, {"error": "storage_unavailable"})
    page.open("/account", ready=DASHBOARD_READY)
    page.wait_for("document.querySelector('[data-testid=\"summary-storage-unavailable\"]')")
    assert page.text("[data-testid='summary-storage-unavailable']") == "Storage totals aren’t available right now."
    assert page.eval("return !!document.querySelector('[data-testid=\"summary-files\"] [role=\"meter\"]');") is False


@pytest.mark.parametrize("appearance", ["light", "dark"])
def test_a_used_up_allowance_is_marked_amber_in_both_appearances(page, appearance):
    device_scheme(page, appearance)
    try:
        page.site.api.reset(signed_in=True, usage=allowance(limit=20, used=20))
        page.open("/account", ready=DASHBOARD_READY)
        usage_card(page)
        fill = page.eval("return getComputedStyle(document.querySelector('[data-testid=\"usage-meter\"] .dash-meter-used')).backgroundColor;")
        red, green, blue = [int(v) for v in fill[fill.index("(") + 1:fill.index(")")].split(",")[:3]]
        assert red > green > blue and red - blue > 120, fill          # Amber, not the ordinary blue.
        assert page.text("[data-testid='usage-meter-caption']") == "Daily allowance\n20 of 20 counted"
    finally:
        device_scheme(page, "light")


def test_states_are_words_with_a_marker_never_capsules(page):
    overview(page, tier="paid", verification=True, billing=paid(days=10), usage=allowance(limit=200, used=3))
    page.wait_for("document.querySelector('[data-testid=\"summary-membership\"]')")
    styles = page.eval("""return [...document.querySelectorAll('.dash-status, [data-testid="account-plan"], [data-testid="account-verification"]')]
      .map(e => { const s = getComputedStyle(e); return [e.textContent.trim(), s.borderTopWidth, s.backgroundColor]; });""")
    assert styles and all(border == "0px" and background in ("rgba(0, 0, 0, 0)", "transparent") for _, border, background in styles), styles
    assert page.eval("return document.querySelectorAll('.dash-pill, .dash-nav-plan, .dash-membership-tag').length;") == 0
    # The Premium avatar keeps its gold ring in the dark appearance too.
    device_scheme(page, "dark")
    try:
        ring = page.eval("return getComputedStyle(document.querySelector('.dash-hero[data-tier=\"paid\"] .dash-avatar')).boxShadow;")
        assert "243, 181, 58" in ring, ring
    finally:
        device_scheme(page, "light")


# The chat's reasoning offer, as the server answers it, and the state Default reasoning settles in once it has. Not offered
# (the default 404): no section. Offered: the section with its choices. Failed: the section with its retry.
PREFERENCE_OFFERS = {
    "not-offered": (None, "!document.querySelector('[data-testid=\"reasoning-preference\"]')", []),
    "offered": ((200, MODES_FREE, {}), "document.querySelector('[data-testid=\"choice-reasoning\"]')", ["reasoning-preference"]),
    "failed": ((503, {"error": "service_unavailable"}, {}),
               "document.querySelector('[data-testid=\"reasoning-options-error\"]')", ["reasoning-preference"]),
}


@pytest.mark.parametrize("offer", list(PREFERENCE_OFFERS))
def test_account_preferences_are_set_apart_from_this_browsers_appearance(page, offer):
    response, settled, reasoning = PREFERENCE_OFFERS[offer]
    page.site.api.reset(signed_in=True, preferences={"reasoning_mode": None, "response_length": "standard"})
    # The offer is held, so the loading state is seen for certain, and the groups are read only once it has settled.
    gate = page.site.api.hold("GET", "/api/chat/reasoning-modes", response)
    groups_js = """return [...document.querySelectorAll('[data-testid^="preferences-"][role="group"]')].map(g => [
        g.dataset.testid, document.getElementById(g.getAttribute('aria-labelledby')).textContent,
        [...g.querySelectorAll('section[data-testid]')].map(s => s.dataset.testid)]);"""
    try:
        page.open("/account/personalization", ready="document.querySelector('[data-testid=\"preferences-browser\"]')?.offsetParent")
        assert gate.arrived.wait(10), "the reasoning offer was never asked"
        # Loading: Default reasoning is shown, saying so, in the account's group.
        assert page.eval(groups_js)[0][2] == ["name-section", "reasoning-preference", "length-preference"]
        assert "Loading reasoning options…" in page.text("[data-testid='reasoning-preference']")
    finally:
        gate.release()
    page.wait_for(settled)
    assert page.eval("return !document.body.textContent.includes('Loading reasoning options…');") is True
    groups = page.eval(groups_js)
    assert groups == [["preferences-account", "Saved to your account", ["name-section", *reasoning, "length-preference"]],
                      ["preferences-browser", "This browser only", ["appearance-section"]]], groups
    assert "Files Kalillac creates, and its short note about each, aren’t affected." in page.text("[data-testid='length-preference']")


def test_the_built_site_carries_no_test_fixture_or_capture_label():
    from test_account_ui import SITE_DIST
    if not (SITE_DIST / "account.html").is_file():
        pytest.skip("site build output not found; run `npm run build` in site/ first")
    built = "\n".join(p.read_text(encoding="utf-8", errors="ignore") for p in SITE_DIST.rglob("*")
                      if p.is_file() and p.suffix in (".js", ".css", ".html"))
    for marker in ("Synthetic test data", "Synthetic account", "isolated integration stage", "member@example.com",
                   "Avery Sample", "Jordan Sample", "kalillac-p4c3int", "p4c3-refine"):
        assert marker not in built, marker
