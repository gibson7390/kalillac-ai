"""Frontend error contract: executable browser tests and static checks.

Browser tests run the real frontend/index.html and frontend/app.js in
headless Microsoft Edge (or another installed Chromium-family browser),
served from a loopback-only HTTP server, with frontend_harness/harness.js
injected before app.js to script fetch and drive the real DOM. No request
leaves the machine: fetch is replaced in the page, every non-loopback
connection is sent to a dead proxy, and every other host name fails to
resolve. On Windows, Edge at its standard path is required; elsewhere the
browser tests skip only when no supported browser exists. The static checks
always run.
"""

from __future__ import annotations

import html
import http.server
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import threading
import time

import pytest


REPO = Path(__file__).resolve().parents[2]
FRONTEND = REPO / "frontend"
APP_JS = FRONTEND / "app.js"
INDEX_HTML = FRONTEND / "index.html"
HARNESS_JS = Path(__file__).resolve().parent / "frontend_harness" / "harness.js"
BACKEND = REPO / "candidate" / "app_fastapi_candidate.py"

EDGE_WINDOWS = Path(r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe")
CACHE_KEY = "20261208-sci8"
CSS_CACHE_KEY = "20261205-sci2"
# The baseline the error-contract slice started from; only app.js, app.css
# (the homepage handoff's embedded presentation) and index.html may differ
# from it under frontend/.
BASELINE_COMMIT = "973e2c9099ca9f44d17821d33b94b849e1fbd749"
# Edge writes internal diagnostics to stderr that vary from run to run (for
# example the task-manager notice, or a blocked identity-image or Cast
# certificate fetch -- blocked by the dead proxy and host-resolver rules,
# which is the isolation working). They are recorded, not treated as
# failures; only these signs of a broken page fail the run.
PAGE_FAILURE_STDERR = ("Page load failed", "Uncaught", "net::ERR_")

UNREACHABLE = "Kalillac couldn't reach the server. Check your connection and try again."
INCOMPLETE = "Kalillac couldn't complete the request. Please try again."
UNREADABLE = "Kalillac couldn't read that request. Please try again."
BUSY = "Kalillac is busy right now. Please try again in a moment."
STOPPED = "Stopped."
FILE_FAILED = "Kalillac couldn't finish working on that file. Please try again."

# The anonymous daily allowance (fixed copy; typographic apostrophes).
DAILY_LIMIT_CODE = "anonymous_daily_limit_reached"
DAILY_LIMIT_NOTE = "You\u2019ve used today\u2019s 10 free responses."
DAILY_LIMIT_TITLE = "Daily limit reached"
DAILY_LIMIT_RESET = "Your free allowance resets at 12:00 AM UTC."
DAILY_LIMIT_BUTTON = "Got it"
DAILY_LIMIT_DIALOG = " ".join((DAILY_LIMIT_TITLE, DAILY_LIMIT_NOTE, DAILY_LIMIT_RESET, DAILY_LIMIT_BUTTON))
DAILY_LIMIT_FORBIDDEN = ("tomorrow", "unlimited", "subscri", "upgrade", "premium", "pricing",
                         "sign up", "sign-up", "signup", "stripe")

# A signed-in account's own daily limit: no number (the allowances are the deployment's), the UTC day.
ACCOUNT_DAILY_LIMIT = "You’ve reached today’s message limit for this account. It resets at 12:00 AM UTC."
# The account's daily bound on provider work, successful or failed (F3): no number either.
ACCOUNT_PROCESSING_LIMIT = "You’ve reached today’s processing limit for this account. It resets at 12:00 AM UTC."

COPY = {
    "invalid_json": UNREADABLE,
    "invalid_body": UNREADABLE,
    "invalid_request": UNREADABLE,
    "empty_message": "Please type a message.",
    "message_too_long": "That message is too long. Please shorten it and try again.",
    "history_too_long": (
        "This conversation is too long to continue. Start a new conversation to keep going."
    ),
    "processing_limit_reached": (
        "This request needed more processing than Kalillac allows for one message. "
        "Try simplifying it or splitting it up."
    ),
    "busy": BUSY,
    "request_cancelled": STOPPED,
    "service_unavailable": "Kalillac is temporarily unavailable. Please try again shortly.",
    "model_provider_unavailable": (
        "Kalillac couldn't get an answer from its AI model just now. Please try again shortly."
    ),
    "request_timeout": (
        "That took too long and was stopped. Please try again, or try a simpler request."
    ),
    "internal_error": "Something went wrong on Kalillac's end. Please try again.",
    DAILY_LIMIT_CODE: DAILY_LIMIT_NOTE,
    # End & erase: a chat request for an ended session, and the end endpoint's
    # content-type refusal (never expected from /api/chat; mapped so it is fixed copy).
    "session_ended": "This conversation was ended. Your next message starts a new one.",
    # Phase 4C.2 chat account binding: the session is not the account the page named (normally the account check
    # starts instead; this copy is for a refusal already overtaken by a newer account answer).
    "account_changed": "The account signed in here changed, so this message wasn't sent.",
    # A signed-in account's own daily limit, and an account V1 refuses (accounts deployments).
    "daily_limit_reached": ACCOUNT_DAILY_LIMIT,
    "account_processing_limit_reached": ACCOUNT_PROCESSING_LIMIT,
    "account_unavailable": "This account isn’t available right now.",
    "unsupported_media_type": UNREADABLE,
    # A reasoning mode the account may not use, and the file assistant's refusals (files deployments).
    "reasoning_mode_not_allowed": "That reasoning mode isn't available for this account.",
    "files_require_premium": "Files are part of Kalillac Premium.",
    # A Space file send's refusals (Phase 3E): still answering, or an earlier request's file could not be checked.
    "conversation_busy": "Kalillac is still working on this conversation. Wait a moment, then try again.",
    "operation_recovery_unavailable": "Kalillac couldn't check on that file just now. Please try again.",
    "operation_recovery_blocked": ("Kalillac couldn't finish that request for a file. Your stored files are "
                                   "unchanged."),
    "not_authenticated": "Sign in to continue.",
    "file_not_found": "An attached file is no longer available. Remove it and try again.",
    "file_assistant_unavailable": FILE_FAILED,
    "model_output_unusable": FILE_FAILED,
    "model_output_incomplete": FILE_FAILED,
    "model_refused": FILE_FAILED,
    "tool_limit_exceeded": FILE_FAILED,
    # The file assistant's image refusals (images deployments).
    "too_many_images": "Attach at most 4 images to one message.",
    "image_unavailable": "An attached image is no longer available. Remove it and try again.",
}
NO_RETRY = {"empty_message", "message_too_long", "history_too_long", "processing_limit_reached",
            DAILY_LIMIT_CODE, "session_ended", "reasoning_mode_not_allowed", "files_require_premium",
            "not_authenticated", "file_not_found", "daily_limit_reached", "account_processing_limit_reached",
            "account_unavailable", "operation_recovery_blocked", "account_changed",
            "too_many_images", "image_unavailable"}

# Text that must never reach the page: raw response fields, HTML error pages,
# provider names and exception messages.
SENTINELS = (
    "RAW-", "SECRET", "OpenAI", "Tavily", "Traceback", "nginx", "Bad Gateway",
    "<html", "teapot", "HARNESS:", "THIS MUST NOT BE RENDERED", "s-ambiguous",
)

GENERIC_FAILURES = {
    "bare_429": BUSY,
    "proxy_502": INCOMPLETE,
    "proxy_503": INCOMPLETE,
    "proxy_504": INCOMPLETE,
    "unknown_status": INCOMPLETE,
    "fetch_reject": UNREACHABLE,
    "reply_missing": INCOMPLETE,
    "reply_empty": INCOMPLETE,
    "reply_whitespace": INCOMPLETE,
    "reply_not_string": INCOMPLETE,
    "success_not_json": INCOMPLETE,
    "success_body_error": INCOMPLETE,
    "success_error_code": INCOMPLETE,
    "success_reply_with_error": INCOMPLETE,
    "render_exception": INCOMPLETE,
    "daily_limit_wrong_status": INCOMPLETE,
    "account_daily_limit_wrong_status": INCOMPLETE,
}

DAILY_LIMIT_SCENARIOS = (
    "daily_limit_escape", "daily_limit_backdrop", "daily_limit_reopen",
    "daily_limit_without_show_modal", "daily_limit_layout_360x640", "daily_limit_after_conversation",
)

# Files: download links in a reply, and the attach control of a files deployment.
FILE_SCENARIOS = ("files_in_reply", "files_offered", "files_offered_no_access", "images_attach_send",
                  "images_refused", "files_edit_confirm", "files_summarize", "files_offered_menu",
                  "files_offered_menu_free", "files_offered_menu_signed_out")
REASONING_SCENARIOS = ("reasoning_offered", "reasoning_free_account", "reasoning_modes_failed",
                       "reasoning_modes_malformed", "reasoning_modes_recovers", "reasoning_modes_delayed",
                       "reasoning_server_default", "reasoning_anonymous",
                       # Phase 4C.3: the account's preferences, from the account answer.
                       "reasoning_preferences_concise", "reasoning_preferences_standard", "reasoning_preferences_lapsed",
                       # Phase 4C.3 acceptance correction: a genuinely new conversation starts with the account's default.
                       "reasoning_preferences_new_conversation", "reasoning_preferences_erase",
                       "reasoning_preferences_delayed_choice", "reasoning_preferences_changed_default",
                       "reasoning_preferences_begun", "reasoning_preferences_lapsed_new", "reasoning_preferences_premium_new",
                       "reasoning_preferences_none_new", "reasoning_preferences_anonymous", "reasoning_preferences_switched",
                       "reasoning_preferences_space", "reasoning_preferences_space_start_beside_empty",
                       "reasoning_preferences_space_start_create")

# Syntax highlighting of rendered fenced code (frontend presentation only).
CODE_SCENARIOS = ("syntax_highlighting", "syntax_highlighting_360x640")
# Required languages (by the label a model would write) and common aliases.
REQUIRED_LANGUAGE_LABELS = (
    "python", "py", "javascript", "js", "typescript", "ts", "html", "css", "json", "sql",
    "bash", "sh", "shell", "java", "c", "cpp", "c++", "csharp", "c#", "markdown", "md",
)
# The vendored bundle's grammar for each required language.
REQUIRED_GRAMMARS = ("python", "javascript", "typescript", "xml", "css", "json", "sql", "bash",
                     "shell", "java", "c", "cpp", "csharp", "markdown")
CODE_SOURCES = {
    "python": 'def greet(name):\n    # Say hello.\n    return f"Hello {name}"\n',
    "javascript": ("const total = [1, 2, 3].reduce((sum, n) => sum + n, 0); // add them\n"
                   "console.log(`total ${total}`);\n"),
    "sql": "SELECT email, COUNT(*) AS n FROM users WHERE active = 1 GROUP BY email HAVING COUNT(*) > 1;\n",
    "json": '{"name": "Ada", "admin": true, "age": 36}\n',
    "html": '<script>alert("test")</script>\n<img src=x onerror="window.__executed=1">\n',
    "foobarlang": "some text that is not code\n",
    "": "unlabeled block\n  keeps   spacing\n",
}
CODE_REPLY = "\n".join([
    "Here is the Python version.", "",
    "```python", "def greet(name):", "    # Say hello.", '    return f"Hello {name}"', "```", "",
    "```javascript", "const total = [1, 2, 3].reduce((sum, n) => sum + n, 0); // add them",
    "console.log(`total ${total}`);", "```", "",
    "```sql", "SELECT email, COUNT(*) AS n FROM users WHERE active = 1 GROUP BY email HAVING COUNT(*) > 1;", "```", "",
    "```json", '{"name": "Ada", "admin": true, "age": 36}', "```", "",
    "```html", '<script>alert("test")</script>', '<img src=x onerror="window.__executed=1">', "```", "",
    "```foobarlang", "some text that is not code", "```", "",
    "```", "unlabeled block", "  keeps   spacing", "```", "",
    "Inline `code` stays plain. This explanation remains normal prose outside the code block.",
])
HIGHLIGHTED_LANGUAGES = ("python", "javascript", "sql", "json", "html")
CODE_BACKGROUND = "#f1f4fa"   # --panel-2, the fenced-code background
HIGHLIGHT_JS = FRONTEND / "vendor" / "highlight" / "highlight.min.js"
HIGHLIGHT_LICENSE = FRONTEND / "vendor" / "highlight" / "LICENSE"
# highlight.js 11.12.0 from @highlightjs/cdn-assets (npm), integrity-checked
# against the registry's sha512 before vendoring.
HIGHLIGHT_JS_SHA256 = "8ab71eb09c51f501e5e25157d9cff100e46cc29bcbfc744d0b746d451fca7f53"
HIGHLIGHT_LICENSE_SHA256 = "6c081431591d9df696c82dc598fe1423765b8a299b200ed00b281afd0f64c490"
VENDORED_HIGHLIGHT = {"frontend/vendor/highlight/highlight.min.js", "frontend/vendor/highlight/LICENSE"}

# Phase 4C.2: the signed-in customer's greeting in the empty workspace.
GREETING_SCENARIOS = ("spaces_greeting_1280x800", "spaces_greeting_long_360x640", "spaces_greeting_long_words_360x640",
                      "spaces_greeting_markup", "spaces_greeting_override", "spaces_greeting_unavailable",
                      "spaces_greeting_restored", "spaces_greeting_hide_return", "spaces_greeting_switched_while_hidden",
                      "spaces_greeting_unavailable_on_return", "spaces_greeting_signed_out_on_return",
                      "spaces_greeting_malformed_on_return", "spaces_greeting_late_after_hide",
                      "spaces_greeting_out_of_order", "spaces_greeting_sign_out_pending")

# Phase 5 navigation: My Spaces beside the conversation (wide screens) and in the drawer (phones).
NAV_SCENARIOS = ("spaces_nav_side_1280x800", "spaces_nav_late_1280x800", "spaces_nav_drawer_390x844",
                 "spaces_nav_focus_1280x800")

# Spaces conversation integrity (2026-12-05): one creation for both New conversation controls.
CREATION_SCENARIOS = ("spaces_create_send_while_pending", "spaces_create_from_empty_with_prompt",
                      "spaces_create_never_reuses", "spaces_create_overlap_bar_first",
                      "spaces_create_overlap_dialog_first", "spaces_create_stale_lists_1280x800",
                      "spaces_create_failures", "spaces_create_while_saving",
                      "spaces_create_exit_while_pending_1280x800", "spaces_greeting_creation_account_switch",
                      # Lifecycle completion (2026-12-05).
                      "spaces_greeting_creation_reconfirm", "spaces_greeting_creation_return", "spaces_create_timeout",
                      "spaces_create_late_after_timeout_1280x800", "spaces_create_older_answer_1280x800",
                      "spaces_create_dialog_dismissed_1280x800", "spaces_create_dialog_escape",
                      "spaces_create_exception_in_answer", "spaces_create_refusal_contract",
                      # Targeted corrections (2026-12-06).
                      "spaces_create_paginated_count_1280x800", "spaces_create_count_overlap_1280x800",
                      "spaces_create_uncertain_list_fails",
                      # Targeted deletion count correction (2026-12-06).
                      "spaces_delete_count_read_committed_1280x800", "spaces_delete_count_read_stale_1280x800",
                      "spaces_create_delete_count_overlap_1280x800", "spaces_delete_count_unknown_outcome_1280x800",
                      # Conversation state reconciliation (2026-12-06).
                      "spaces_delete_uncertain_full_list_1280x800", "spaces_create_late_after_deleted_1280x800",
                      # A count read while a creation was pending (2026-12-08).
                      "spaces_create_late_after_deleted_read_overlap_1280x800",
                      "spaces_open_late_after_deleted_1280x800", "spaces_delete_uncertain_reconfirm_once_1280x800",
                      # Active conversation deletion safety (2026-12-06).
                      "spaces_delete_active_during_check_1280x800", "spaces_delete_active_after_check_1280x800",
                      "spaces_delete_active_while_withheld_1280x800", "spaces_delete_active_while_sending_1280x800",
                      "spaces_delete_active_after_sending_1280x800", "spaces_delete_active_sending_and_check_1280x800",
                      "spaces_delete_active_other_while_sending_1280x800")

SCENARIOS = (
    [f"code_{code}" for code in COPY]
    + list(GENERIC_FAILURES)
    + [
        "success", "stop", "stop_then_retry", "retry_success", "retry_fails_again",
        "newer_draft_during_request", "edited_draft_then_retry", "unedited_draft_retry",
        "history_too_long_new_conversation", "success_copy_and_retry", "code_block_copy",
        "accounts_offered", "success_no_account_link", "accounts_signed_in_menu",
        "cleared_draft_then_retry", "retry_completed_with_later_failure",
        "message_too_long_4001",
    ]
    + list(DAILY_LIMIT_SCENARIOS)
    + list(CODE_SCENARIOS)
    + ["highlight_languages"]
    + list(FILE_SCENARIOS)
    + list(REASONING_SCENARIOS)
    + ["appearance_dialog_1280x800", "spaces_placeholders_1280x800", "spaces_placeholders_360x640",
       "spaces_placeholder_instructions_1280x800", "spaces_open_send_leave", "spaces_leave_temporary", "spaces_files_leave_temporary",
       "spaces_start_twice", "spaces_confirm_twice_while_creating", "spaces_other_conversation_while_opening", "spaces_open_fails", "spaces_create_fails", "spaces_close_while_opening", "spaces_files_select_nothing", "spaces_files_select_draft", "spaces_files_select_attachment", "spaces_files_select_format", "spaces_files_select_everything", "spaces_failed_exchange_leave", "spaces_retry_keeps_the_key", "spaces_create", "spaces_not_offered",
       "spaces_header_360x640", "spaces_manage", "spaces_earlier_messages", "spaces_with_modes",
       "spaces_conversations_edit", "spaces_manage_360x640", "spaces_account_menu", "spaces_restore_from_address",
       "spaces_restore_refused", "spaces_list_from_address", "spaces_new_beside_empty", "spaces_signed_out_accounts",
       "spaces_save_status", "spaces_search_1280x800", "spaces_long_list_360x640", "spaces_long_list_1280x800",
       "spaces_more_conversations", "reasoning_learn_more", "reasoning_learn_more_accounts",
       "reasoning_learn_more_360x640", "spaces_save_ambiguous", "spaces_empty_opens_with_what_the_server_holds",
       "reasoning_unoffered", "reasoning_premium_unstated", "reasoning_keyboard"]
    + list(GREETING_SCENARIOS)
    + list(NAV_SCENARIOS)
    + list(CREATION_SCENARIOS)
)


# --- browser discovery -------------------------------------------------------------------------


def find_browser() -> Path | None:
    if os.name == "nt":
        return EDGE_WINDOWS if EDGE_WINDOWS.is_file() else None

    for name in ("microsoft-edge", "microsoft-edge-stable", "chromium", "chromium-browser",
                 "google-chrome", "google-chrome-stable"):
        found = shutil.which(name)
        if found:
            return Path(found)

    return None


# --- loopback server ------------------------------------------------------------------------------


class Harness:
    """A loopback-only server for the real frontend plus the harness routes.
    Every requested path is recorded; anything unexpected is a failure."""

    ALLOWED = re.compile(
        r"^(/app/(\?scenario=[a-z0-9_]+)?|/app/[A-Za-z0-9_./-]+(\?v=[A-Za-z0-9._-]+)?"
        r"|/__harness__/harness\.js|/__harness__/runner\?scenarios=[a-z0-9_,]+|/__harness__/tick"
        # Phase 4C.1: the navy header shows the reversed logo.
        r"|/favicon\.ico|/assets/kalillac-ai-logo(-reversed)?\.png\?v=[A-Za-z0-9-]+)$"
    )

    def __init__(self):
        self.paths: list[str] = []
        self.unexpected: list[str] = []
        harness = self

        class Handler(http.server.BaseHTTPRequestHandler):
            def do_GET(self):
                harness.paths.append(self.path)

                if not Harness.ALLOWED.match(self.path):
                    harness.unexpected.append(self.path)

                status, ctype, body = harness.route(self.path)
                self.send_response(status)
                self.send_header("Content-Type", ctype)
                self.send_header("Content-Length", str(len(body)))
                self.send_header("Cache-Control", "no-store")
                self.end_headers()
                self.wfile.write(body)

            def do_POST(self):
                harness.paths.append("POST " + self.path)
                harness.unexpected.append("POST " + self.path)
                self.send_response(404)
                self.send_header("Content-Length", "0")
                self.end_headers()

            def log_message(self, *args):
                pass

        self.server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)

    @property
    def origin(self) -> str:
        return f"http://127.0.0.1:{self.server.server_address[1]}"

    def route(self, raw_path: str):
        path = raw_path.split("?", 1)[0]

        if path == "/app/":
            page = INDEX_HTML.read_text(encoding="utf-8")
            marker = "<!-- Local vendored libraries only"
            assert page.count(marker) == 1
            page = page.replace(
                marker, '<script src="/__harness__/harness.js"></script>\n  ' + marker, 1
            )
            return 200, "text/html; charset=utf-8", page.encode("utf-8")

        if path == "/__harness__/harness.js":
            return 200, "text/javascript", HARNESS_JS.read_bytes()

        if path == "/__harness__/tick":
            # A real round trip for the harness: while it is pending, the page's virtual time waits (see harness.js,
            # announceFromOtherTab).
            return 200, "text/plain", b""

        if path == "/__harness__/runner":
            page = ('<!DOCTYPE html><html><body><pre id="results">PENDING</pre>'
                    '<script src="/__harness__/harness.js"></script></body></html>')
            return 200, "text/html; charset=utf-8", page.encode("utf-8")

        if path.startswith("/app/"):
            target = (FRONTEND / path[len("/app/"):]).resolve()

            if FRONTEND.resolve() in target.parents and target.is_file():
                ctype = {
                    ".js": "text/javascript", ".css": "text/css", ".html": "text/html",
                    ".woff2": "font/woff2", ".woff": "font/woff", ".ttf": "font/ttf",
                }.get(target.suffix, "application/octet-stream")
                return 200, ctype, target.read_bytes()

        return 404, "text/plain", b""

    def __enter__(self):
        self.thread.start()
        return self

    def __exit__(self, *exc):
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(10)


def run_browser(browser: Path, url: str, profile: Path):
    args = [
        str(browser),
        "--headless=new",
        "--disable-gpu",
        "--no-first-run",
        "--no-default-browser-check",
        "--disable-extensions",
        "--disable-sync",
        "--disable-background-networking",
        "--disable-component-update",
        "--disable-default-apps",
        f"--user-data-dir={profile}",
        # Every non-loopback connection goes to a dead proxy; only 127.0.0.1
        # bypasses it. ("<-loopback>" would REMOVE the loopback bypass.)
        "--proxy-server=http://127.0.0.1:9",
        "--proxy-bypass-list=127.0.0.1",
        # No other host name resolves.
        "--host-resolver-rules=MAP * ~NOTFOUND , EXCLUDE 127.0.0.1",
        "--virtual-time-budget=600000",
        "--dump-dom",
        url,
    ]

    if os.name != "nt":
        args.insert(1, "--no-sandbox")

    return subprocess.run(
        args, capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=240,
    )


@pytest.fixture(scope="module")
def browser_results(tmp_path_factory):
    browser = find_browser()

    if browser is None:
        if os.name == "nt":
            pytest.fail(f"Microsoft Edge is required on Windows and was not found at {EDGE_WINDOWS}")
        pytest.skip("no supported Chromium-family browser is installed")

    profile = tmp_path_factory.mktemp("edge-profile")

    with Harness() as harness:
        url = f"{harness.origin}/__harness__/runner?scenarios={','.join(SCENARIOS)}"
        result = run_browser(browser, url, profile)
        paths, unexpected = list(harness.paths), list(harness.unexpected)

    shutil.rmtree(profile, ignore_errors=True)

    diagnostics = (
        f"browser={browser}\nexit={result.returncode}\nstdout={result.stdout[-4000:]}\n"
        f"stderr={result.stderr[-4000:]}\npaths={paths}"
    )
    match = re.search(r'<pre id="results">(.*?)</pre>', result.stdout, re.S)
    assert result.returncode == 0 and match, diagnostics

    stderr_lines = [line for line in result.stderr.splitlines() if line.strip()]
    results = json.loads(html.unescape(match.group(1)))

    return {
        "results": results,
        "paths": paths,
        "unexpected": unexpected,
        "stderr_lines": stderr_lines,
        "diagnostics": diagnostics,
    }


def scenario(browser_results, name):
    result = browser_results["results"][name]
    assert result.get("error") is None, (name, result, browser_results["diagnostics"])
    return result


def step(result, label):
    return next(s for s in result["steps"] if s["label"] == label)


def assert_idle(snap, composer=None):
    """Controls are back to the not-busy state after a terminal outcome."""
    assert snap["readOnly"] is False
    assert snap["sendIsStop"] is False
    assert snap["sendLabel"] == "Send message"
    assert snap["sendDisabled"] is (not (snap["composer"] or "").strip())
    assert snap["heightStyle"].endswith("px")

    if composer is not None:
        assert snap["composer"] == composer


def assert_failed(snap, message, retry, user="first question"):
    """One user row and one result row carrying exactly one fixed note."""
    assert snap["users"] == [user]
    assert snap["rowOrder"] == ["user", "assistant"]
    (row,) = snap["assistants"]
    assert [note["text"] for note in row["notes"]] == [message]
    assert row["text"] == message                 # no partial answer beside the note
    assert row["actions"] == (["Retry"] if retry else [])
    assert row["visibleActionBar"] is retry


def assert_clean(result):
    for snap in result["steps"]:
        for sentinel in SENTINELS:
            assert sentinel not in snap["threadText"], (sentinel, snap["label"])


def bodies(result):
    return [request["body"] for request in result["requests"]]


# --- browser isolation ---------------------------------------------------------------------------


def test_browser_served_only_approved_loopback_paths(browser_results):
    assert browser_results["unexpected"] == []
    assert any(p.startswith("/app/app.js?v=" + CACHE_KEY) for p in browser_results["paths"])
    assert not any(p.startswith("POST") for p in browser_results["paths"])


def test_browser_reports_no_page_failure(browser_results):
    failures = [line for line in browser_results["stderr_lines"]
                if any(sign in line for sign in PAGE_FAILURE_STDERR)]
    assert failures == [], browser_results["diagnostics"]


def test_every_scenario_completed(browser_results):
    assert set(browser_results["results"]) == set(SCENARIOS)

    for name in SCENARIOS:
        assert browser_results["results"][name].get("error") is None, name
    # Only the two scenarios in which the server stops naming the account shown ask for the page to be replaced
    # (Phase 4C.2 protected-state correction); every other scenario stays on its own page.
    replaced = {name for name in SCENARIOS if browser_results["results"][name].get("replacements")}
    # The account-switch preference scenario (Phase 4C.3 acceptance correction) is the third; the account switch during
    # a conversation's creation (Spaces conversation integrity, 2026-12-05) the fourth.
    assert replaced == {"spaces_greeting_restored", "spaces_greeting_signed_out_on_return",
                        "reasoning_preferences_switched", "spaces_greeting_creation_account_switch"}, replaced


def test_no_request_left_the_page(browser_results):
    for name, result in browser_results["results"].items():
        for request in result["requests"]:
            if name.startswith(("files_offered", "files_edit_confirm", "files_summarize", "spaces_files_")) \
                    and request["url"] == "/api/files":
                continue                      # A files deployment's account probe and upload (tested below).
            if name.startswith("images_") and (request["url"] == "/api/files" or (
                    request["url"].startswith("/api/files/") and request["method"] == "GET")):
                continue                      # An images deployment's upload and preview (tested below).
            if name.startswith(("spaces_", "reasoning_preferences_space")) and request["url"].startswith("/api/spaces"):
                continue                      # A Spaces deployment's requests (tested below).
            if name == "reasoning_preferences_erase" and (request["url"], request["method"]) == ("/api/chat/session/end", "POST"):
                continue                      # End & erase, before the next conversation's default (tested below).
            if name in ("spaces_account_menu", "spaces_greeting_sign_out_pending") \
                    and (request["url"], request["method"]) == ("/api/account/logout", "POST"):
                continue                      # The account menu's Sign out (tested below).
            assert request["url"] == "/api/chat" and request["method"] == "POST", name


# --- fixed backend codes ------------------------------------------------------------------------


@pytest.mark.parametrize("code", list(COPY))
def test_backend_code_shows_fixed_copy_and_action(browser_results, code):
    result = scenario(browser_results, f"code_{code}")
    failed = step(result, "failed")
    message = COPY[code]

    if code == DAILY_LIMIT_CODE:
        # Not an answer: the refused prompt is rolled back into the composer
        # and sending pauses (its own tests cover the dialog and the note).
        assert_limit_paused(failed, notice=False)
    else:
        if code == "history_too_long":
            assert failed["assistants"][0]["actions"] == ["New conversation"]
            assert [n["text"] for n in failed["assistants"][0]["notes"]] == [message]
        else:
            assert_failed(failed, message, retry=code not in NO_RETRY)
        # The submitted text is restored and controls are idle again.
        assert_idle(failed, composer="first question")
    assert_clean(result)

    # The failure never enters history, and a deliberate new send replaces it.
    after = step(result, "after-new-send")
    first, second = bodies(result)
    assert first == {"message": "first question", "history": [], "session_id": None}
    assert second == {"message": "next question", "history": [], "session_id": None}
    assert after["users"] == ["next question"]
    assert after["rowOrder"] == ["user", "assistant"]
    assert after["assistants"][0]["notes"] == []
    assert after["assistants"][0]["text"].strip() == "Fine."
    assert_idle(after, composer="")


@pytest.mark.parametrize("name, message", list(GENERIC_FAILURES.items()))
def test_status_and_processing_failures_use_the_right_wording(browser_results, name, message):
    result = scenario(browser_results, name)
    failed = step(result, "failed")

    assert_failed(failed, message, retry=True)
    assert_idle(failed, composer="first question")
    assert_clean(result)

    # Only a genuine fetch rejection says the server could not be reached.
    if name != "fetch_reject":
        assert UNREACHABLE not in failed["threadText"]

    after = step(result, "after-new-send")
    assert bodies(result)[1]["history"] == []
    assert after["users"] == ["next question"]
    assert after["assistants"][0]["text"].strip() == "Fine."


def test_empty_replies_never_render_an_empty_bubble(browser_results):
    for name in ("reply_missing", "reply_empty", "reply_whitespace", "reply_not_string"):
        failed = step(scenario(browser_results, name), "failed")
        (row,) = failed["assistants"]
        # The only content is the note: no empty answer bubble, no Copy action.
        assert row["text"] == INCOMPLETE
        assert "Copy" not in row["actions"]


def test_reply_with_error_code_is_incomplete_and_commits_nothing(browser_results):
    result = scenario(browser_results, "success_reply_with_error")
    failed = step(result, "failed")
    after = step(result, "after-new-send")
    first, second = bodies(result)

    assert_failed(failed, INCOMPLETE, retry=True)
    assert "THIS MUST NOT BE RENDERED" not in failed["threadText"]
    assert "THIS MUST NOT BE RENDERED" not in after["threadText"]
    # Neither its session id nor a turn was committed.
    assert first["session_id"] is None
    assert second == {"message": "next question", "history": [], "session_id": None}


def test_rendering_failure_is_incomplete_not_unreachable(browser_results):
    result = scenario(browser_results, "render_exception")
    failed = step(result, "failed")

    assert_failed(failed, INCOMPLETE, retry=True)
    assert "<strong>" not in failed["assistants"][0]["html"]
    assert bodies(result)[1]["history"] == []


# --- success, Stop and Retry ---------------------------------------------------------------------


def test_success_renders_sanitized_markdown_and_one_turn(browser_results):
    result = scenario(browser_results, "success")
    first = step(result, "first")
    (row,) = first["assistants"]

    assert "<strong>world</strong>" in row["html"]
    assert "onerror" not in row["html"] and "<script" not in row["html"]
    assert row["notes"] == []
    assert row["actions"] == ["Copy", "Retry"]
    assert_idle(first, composer="")

    first_body, second_body = bodies(result)
    assert first_body["history"] == []
    assert second_body["history"] == [
        {"role": "user", "content": "first question"},
        {"role": "assistant",
         "content": "Hello **world** <img src=x onerror=alert(1)><script>alert(2)</script>"},
    ]
    assert second_body["session_id"] == "s-1"


def test_stop_shows_stopped_restores_text_and_skips_history(browser_results):
    result = scenario(browser_results, "stop")
    in_flight = step(result, "in-flight")
    stopped = step(result, "stopped")

    assert in_flight["readOnly"] is True and in_flight["sendIsStop"] is True
    assert in_flight["composer"] == ""
    assert_failed(stopped, STOPPED, retry=True)
    assert stopped["assistants"][0]["notes"][0]["kind"] == "notice-note"
    assert_idle(stopped, composer="first question")
    assert bodies(result)[1]["history"] == []
    assert step(result, "after-new-send")["users"] == ["next question"]


def test_retry_after_stop_reuses_the_exchange(browser_results):
    result = scenario(browser_results, "stop_then_retry")
    retried = step(result, "retried")
    first, second = bodies(result)

    assert second == first
    assert retried["users"] == ["first question"]
    assert retried["assistants"][0]["text"].strip() == "Recovered."
    assert retried["assistants"][0]["actions"] == ["Copy", "Retry"]
    assert_idle(retried, composer="")


def test_retry_reuses_text_history_and_rows(browser_results):
    result = scenario(browser_results, "retry_success")
    failed = step(result, "failed")
    retried = step(result, "retried")
    after = step(result, "after-third")
    earlier, failing, retry, third = bodies(result)

    pair = [{"role": "user", "content": "earlier question"},
            {"role": "assistant", "content": "Earlier answer."}]
    assert failing == {"message": "failing question", "history": pair, "session_id": "s-1"}
    assert retry == failing                               # exact text and pre-send history
    assert failed["users"] == ["earlier question", "failing question"]
    assert retried["users"] == ["earlier question", "failing question"]   # no duplicate row
    assert retried["rowOrder"] == ["user", "assistant", "user", "assistant"]
    assert retried["assistants"][1]["text"].strip() == "Recovered."
    assert retried["assistants"][1]["notes"] == []
    assert_idle(retried, composer="")                     # restored text was reclaimed
    # Exactly one completed turn was added by the successful Retry.
    assert third["history"] == pair + [
        {"role": "user", "content": "failing question"},
        {"role": "assistant", "content": "Recovered."},
    ]
    assert after["users"] == ["earlier question", "failing question", "third question"]


def test_second_failure_keeps_one_failed_exchange(browser_results):
    result = scenario(browser_results, "retry_fails_again")
    snap = step(result, "failed-twice")

    assert snap["users"] == ["earlier question", "failing question"]
    assert snap["rowOrder"] == ["user", "assistant", "user", "assistant"]
    row = snap["assistants"][1]
    assert [n["text"] for n in row["notes"]] == [COPY["service_unavailable"]]
    assert row["actions"] == ["Retry"]
    assert_idle(snap, composer="failing question")


def test_successful_answer_copy_and_retry_still_work(browser_results):
    result = scenario(browser_results, "success_copy_and_retry")
    copied = step(result, "copied")
    regenerated = step(result, "regenerated")
    first, regen, nxt = bodies(result)

    assert "Copied" in copied["assistants"][0]["actions"]
    assert result["copied"] == ["Answer one."]             # the turn's own answer text
    # Same text and pre-turn history; the session the first reply opened is kept.
    assert (regen["message"], regen["history"]) == (first["message"], first["history"])
    assert (first["session_id"], regen["session_id"]) == (None, "s-1")
    assert regenerated["users"] == ["question one"]
    assert regenerated["assistants"][0]["text"].strip() == "Answer one, again."
    assert nxt["history"] == [{"role": "user", "content": "question one"},
                              {"role": "assistant", "content": "Answer one, again."}]


# --- draft protection -----------------------------------------------------------------------------


def test_newer_draft_during_a_request_is_never_overwritten(browser_results):
    snap = step(scenario(browser_results, "newer_draft_during_request"), "failed")

    assert_failed(snap, BUSY, retry=True, user="original question")
    assert_idle(snap, composer="a newer draft")


def test_edited_restored_draft_survives_a_failed_retry(browser_results):
    result = scenario(browser_results, "edited_draft_then_retry")

    assert step(result, "restored")["composer"] == "original question"
    snap = step(result, "failed-again")
    assert_idle(snap, composer="original question, edited")
    # Retry still sends the original text, not the edited draft.
    assert [b["message"] for b in bodies(result)] == ["original question"] * 2


def test_unedited_restored_draft_is_reclaimed_then_restored(browser_results):
    result = scenario(browser_results, "unedited_draft_retry")

    assert step(result, "retry-in-flight")["composer"] == ""
    assert_idle(step(result, "failed-again"), composer="original question")


def test_cleared_draft_stays_empty_after_a_failed_retry(browser_results):
    result = scenario(browser_results, "cleared_draft_then_retry")

    assert step(result, "restored")["composer"] == "original question"
    assert step(result, "cleared")["composer"] == ""
    snap = step(result, "failed-again")

    assert_failed(snap, COPY["service_unavailable"], retry=True, user="original question")
    assert_idle(snap, composer="")                       # the user's clear is kept
    first, retry = bodies(result)
    assert retry == first == {"message": "original question", "history": [], "session_id": None}


def test_retrying_a_completed_answer_removes_a_later_failed_exchange(browser_results):
    result = scenario(browser_results, "retry_completed_with_later_failure")
    failed = step(result, "failed")
    regenerated = step(result, "regenerated")
    after = step(result, "after-next")
    first, failing, regen, nxt = bodies(result)

    assert failed["users"] == ["question one", "question two"]
    assert failed["composer"] == "question two"

    # The failed exchange's two rows are gone; the first user row is kept once,
    # followed only by its regenerated answer.
    assert regenerated["users"] == ["question one"]
    assert regenerated["rowOrder"] == ["user", "assistant"]
    assert regenerated["assistants"][0]["text"].strip() == "Answer one, regenerated."
    assert regenerated["assistants"][0]["notes"] == []
    # The other exchange's restored draft is not touched.
    assert_idle(regenerated, composer="question two")

    assert failing["history"] == [{"role": "user", "content": "question one"},
                                  {"role": "assistant", "content": "Answer one."}]
    assert (regen["message"], regen["history"]) == ("question one", [])
    assert regen["session_id"] == "s-1"
    assert nxt["history"] == [{"role": "user", "content": "question one"},
                              {"role": "assistant", "content": "Answer one, regenerated."}]
    assert after["users"] == ["question one", "question three"]


# --- new conversation ------------------------------------------------------------------------------


def test_history_too_long_offers_a_real_new_conversation(browser_results):
    result = scenario(browser_results, "history_too_long_new_conversation")
    too_long = step(result, "too-long")
    reset = step(result, "reset")
    after = step(result, "after-reset-send")

    row = too_long["assistants"][1]
    assert row["actions"] == ["New conversation"]          # and no Retry
    assert [n["text"] for n in row["notes"]] == [COPY["history_too_long"]]

    # The reset sends nothing, clears every message and shows the empty state.
    assert reset["requestCount"] == too_long["requestCount"] == 2
    assert reset["users"] == [] and reset["assistants"] == [] and reset["rowOrder"] == []
    assert reset["emptyShown"] is True and reset["conversationEmpty"] is True
    assert reset["focusIsComposer"] is True
    assert_idle(reset, composer="a draft to keep")

    # TURNS and the session were cleared through the real state.
    assert bodies(result)[2] == {"message": "fresh question", "history": [], "session_id": None}
    assert after["users"] == ["fresh question"]
    assert after["emptyShown"] is False


# --- input limit and the embedded handoff signal ---------------------------------------------------


def test_input_over_4000_characters_is_sent_once_and_refused_with_fixed_copy(browser_results):
    result = scenario(browser_results, "message_too_long_4001")
    failed = step(result, "failed")
    (body,) = bodies(result)

    # The client neither truncates nor blocks it; the backend's 4,000-character
    # limit answers message_too_long and the fixed copy is shown.
    assert body == {"message": "x" * 4001, "history": [], "session_id": None}
    assert_failed(failed, COPY["message_too_long"], retry=False, user="x" * 4001)
    assert_idle(failed, composer="x" * 4001)


# --- the anonymous daily limit ----------------------------------------------------------------


def assert_dialog_open(snap):
    dialog = snap["limitDialog"]
    assert dialog["open"] is True and dialog["modal"] is True, snap["label"]
    assert dialog["text"] == DAILY_LIMIT_DIALOG
    assert dialog["focusIsOk"] is True and snap["focusIsComposer"] is False


def assert_dialog_closed(snap, focus_composer=True):
    assert snap["limitDialog"]["open"] is False, snap["label"]
    assert snap["limitDialog"]["modal"] is False
    if focus_composer:
        assert snap["focusIsComposer"] is True, snap["label"]


LIMIT_NOTICE_TEXT = ("You’ve used today’s 10 free responses. Your free allowance resets at 12:00 AM UTC. "
                     "Your message wasn’t sent; it is still in the message box.")


def assert_limit_paused(snap, composer="first question", users=(), notice=True):
    """The refused prompt left no row and no assistant notice behind; its text
    is back in the editable composer; sending is paused; and the one composer
    note is shown (after the dialog closes) or not (while it is open)."""
    assert snap["users"] == list(users), snap["label"]
    assert all(not row["notes"] for row in snap["assistants"]), snap["label"]   # no quota bubble
    assert DAILY_LIMIT_NOTE not in snap["threadText"], snap["label"]
    assert snap["composer"] == composer and snap["readOnly"] is False, snap["label"]
    assert snap["sendIsStop"] is False and snap["sendLabel"] == "Send message"
    assert snap["sendDisabled"] is True, snap["label"]                      # paused, though a draft exists
    assert snap["sendDescribedBy"] == "limit-notice"
    note = snap["limitNotice"]
    assert note["shown"] is notice and note["count"] == (1 if notice else 0), snap["label"]
    assert note["text"] == LIMIT_NOTICE_TEXT and note["role"] == "status" and note["live"] == "polite"


def test_daily_limit_rolls_back_the_prompt_into_the_composer_and_opens_one_dialog(browser_results):
    result = scenario(browser_results, f"code_{DAILY_LIMIT_CODE}")
    failed, closed = step(result, "failed"), step(result, "closed")

    assert_dialog_open(failed)
    # No user bubble, no Kalillac row: the empty state is back, the text is in the composer.
    assert_limit_paused(failed, notice=False)
    assert failed["rowOrder"] == [] and failed["emptyShown"] is True
    # Got it: the dialog closes, one composer note replaces it, focus returns to the draft.
    assert_dialog_closed(closed)
    assert_limit_paused(closed)


def test_daily_limit_pause_ignores_every_submission_path_and_keeps_the_draft_editable(browser_results):
    result = scenario(browser_results, f"code_{DAILY_LIMIT_CODE}")
    blocked, edited = step(result, "blocked"), step(result, "edited")

    # Send clicks, Enter and the form's own submit sent nothing and reopened nothing.
    assert_limit_paused(blocked)
    assert blocked["requestCount"] == 1 and blocked["limitDialog"]["open"] is False
    # The composer stays editable while paused.
    assert_limit_paused(edited, composer="first question, revised")
    assert edited["requestCount"] == 1


def test_daily_limit_pause_lifts_at_the_next_utc_midnight(browser_results):
    result = scenario(browser_results, f"code_{DAILY_LIMIT_CODE}")
    released, after = step(result, "released"), step(result, "after-new-send")

    # The harness clock reads 12:00:00 UTC: one release timer, 12 hours (+1 s) out.
    assert released["longTimerDelays"] == [12 * 3600 * 1000 + 1000]
    assert released["limitNotice"]["shown"] is False and released["limitNotice"]["count"] == 0
    assert released["sendDisabled"] is False and released["sendDescribedBy"] is None
    assert released["composer"] == "first question, revised"
    assert_dialog_closed(after)
    assert after["users"] == ["next question"] and after["assistants"][0]["text"].strip() == "Fine."
    assert [b["message"] for b in bodies(result)] == ["first question", "next question"]


def test_daily_limit_after_a_conversation_removes_only_the_refused_rows(browser_results):
    result = scenario(browser_results, "daily_limit_after_conversation")
    refused, closed = step(result, "refused"), step(result, "closed")
    assert_dialog_open(refused)
    for snap, notice in ((refused, False), (closed, True)):
        assert_limit_paused(snap, composer="second question", users=["earlier question"], notice=notice)
        assert snap["rowOrder"] == ["user", "assistant"]
        assert snap["assistants"][0]["text"].strip() == "Earlier answer."


def test_daily_limit_escape_closes_through_the_cancel_handler(browser_results):
    result = scenario(browser_results, "daily_limit_escape")
    assert_dialog_open(step(result, "open"))
    closed = step(result, "closed")
    assert closed["limitDialog"]["cancelPrevented"] is True   # One close function, not the default.
    assert_dialog_closed(closed)
    assert_limit_paused(closed)


def test_daily_limit_backdrop_click_closes_but_a_panel_click_does_not(browser_results):
    result = scenario(browser_results, "daily_limit_backdrop")
    assert_dialog_open(step(result, "panel-click"))
    closed = step(result, "closed")
    assert_dialog_closed(closed)
    assert_limit_paused(closed)


def test_daily_limit_dialog_opens_once_per_refusal(browser_results):
    result = scenario(browser_results, "daily_limit_reopen")
    assert_dialog_closed(step(result, "first-closed"))
    # A second attempt while paused: nothing sent, no second dialog, still one note.
    blocked = step(result, "blocked")
    assert_dialog_closed(blocked, focus_composer=False)
    assert_limit_paused(blocked, composer="second question")
    assert blocked["requestCount"] == 1
    # After the release, a new refusal opens the dialog again, once.
    reopened = step(result, "reopened")
    assert_dialog_open(reopened)
    assert_limit_paused(reopened, composer="second question", notice=False)
    assert_dialog_closed(step(result, "second-closed"))
    assert [b["message"] for b in bodies(result)] == ["first question", "second question"]


def test_daily_limit_without_show_modal_shows_only_the_composer_note(browser_results):
    failed = step(scenario(browser_results, "daily_limit_without_show_modal"), "failed")
    assert_dialog_closed(failed, focus_composer=False)
    assert_limit_paused(failed)


def test_daily_limit_dialog_fits_a_360_by_640_viewport(browser_results):
    snap = step(scenario(browser_results, "daily_limit_layout_360x640"), "open")
    assert_dialog_open(snap)
    layout = snap["layout"]
    assert layout["viewport"] == [360, 640]
    left, top, right, bottom = layout["dialog"]
    assert 0 <= left < right <= 360 and 0 <= top < bottom <= 640, layout
    b_left, b_top, b_right, b_bottom = layout["button"]
    assert left <= b_left < b_right <= right and top <= b_top < b_bottom <= bottom, layout
    assert b_bottom - b_top >= 44, layout
    assert layout["dialogOverflowX"] <= 0 and layout["dialogOverflowY"] <= 0, layout
    assert layout["pageOverflowX"] <= 0, layout


def test_busy_and_bare_429_keep_retry_and_never_open_the_dialog(browser_results):
    for name in ("code_busy", "bare_429"):
        failed = step(scenario(browser_results, name), "failed")
        assert_failed(failed, BUSY, retry=True)
        assert failed["limitDialog"]["open"] is False, name


def test_dialog_stays_closed_unless_the_daily_limit_code_arrives(browser_results):
    limit_scenarios = {f"code_{DAILY_LIMIT_CODE}", *DAILY_LIMIT_SCENARIOS} - {"daily_limit_without_show_modal"}
    for name, result in browser_results["results"].items():
        snaps = [s for s in result["steps"] if "limitDialog" in s]
        assert snaps, name
        for snap in snaps:
            assert snap["limitDialog"] is not None, name
            if name not in limit_scenarios:
                assert snap["limitDialog"]["open"] is False, (name, snap["label"])
                assert snap["limitDialog"]["text"] == DAILY_LIMIT_DIALOG   # Never rewritten.


def test_daily_limit_never_shows_server_text(browser_results):
    for name in (f"code_{DAILY_LIMIT_CODE}", *DAILY_LIMIT_SCENARIOS):
        result = scenario(browser_results, name)
        assert_clean(result)
        for snap in result["steps"]:
            assert snap["limitDialog"]["text"] == DAILY_LIMIT_DIALOG, (name, snap["label"])
            for sentinel in SENTINELS:
                assert sentinel not in snap["limitDialog"]["text"], (name, sentinel)


def daily_limit_markup() -> str:
    page = INDEX_HTML.read_text(encoding="utf-8")
    start = page.index('<dialog class="limit-dialog"')
    return page[start:page.index("</dialog>", start) + len("</dialog>")]


def test_daily_limit_markup_is_fixed_accessible_copy():
    markup = daily_limit_markup()
    page = INDEX_HTML.read_text(encoding="utf-8")

    # Exactly eight native dialogs: this one, the End & erase confirmation, Spaces, the reasoning modes, (Phase 4B)
    # the confirmation before a Space conversation replaces a temporary one, (Phase 4C.1) Appearance, and (Phase 5)
    # the My Spaces drawer and the rename/delete confirmation.
    assert page.count("<dialog") == 8
    assert page.count('<dialog class="appearance-dialog" id="appearance-dialog" aria-labelledby="appearance-dialog-title" '
                      'aria-describedby="appearance-dialog-text">') == 1
    assert page.count('<dialog class="erase-dialog leave-dialog" id="leave-dialog" aria-labelledby="leave-dialog-title" '
                      'aria-describedby="leave-dialog-text">') == 1
    assert page.count('<dialog class="spaces-dialog" id="spaces-dialog"') == 1
    assert page.count('<dialog class="modes-dialog" id="modes-dialog" aria-labelledby="modes-dialog-title">') == 1
    assert page.count('<dialog class="erase-dialog" id="erase-dialog"') == 1
    assert ('<dialog class="limit-dialog" id="limit-dialog" aria-labelledby="limit-dialog-title" '
            'aria-describedby="limit-dialog-text limit-dialog-reset">') in markup
    assert f'<h2 class="limit-dialog-title" id="limit-dialog-title">{DAILY_LIMIT_TITLE}</h2>' in markup
    assert f'<p class="limit-dialog-text" id="limit-dialog-text">{DAILY_LIMIT_NOTE}</p>' in markup
    assert f'<p class="limit-dialog-text" id="limit-dialog-reset">{DAILY_LIMIT_RESET}</p>' in markup
    assert (f'<button type="button" class="limit-dialog-ok" id="limit-dialog-ok">{DAILY_LIMIT_BUTTON}'
            '</button>') in markup
    assert "Retry" not in markup


def test_daily_limit_copy_avoids_unapproved_claims():
    source = js_source()
    outcome = source[source.index("var OUTCOME_DAILY_LIMIT"):]
    outcome = outcome[: outcome.index("\n")]
    page = INDEX_HTML.read_text(encoding="utf-8")
    note = page[page.index('<div class="limit-notice"'):]
    note = note[: note.index("</div>")]
    for text in (daily_limit_markup().lower(), outcome.lower(), f'"{DAILY_LIMIT_NOTE}"'.lower(), note.lower()):
        for word in DAILY_LIMIT_FORBIDDEN:
            assert word not in text, word
    assert f'var COPY_DAILY_LIMIT = "{DAILY_LIMIT_NOTE}";' in source
    assert 'action: null, dialog: true' in outcome
    # The composer note is fixed markup with the dialog's own reset wording.
    assert '<div class="limit-notice" id="limit-notice" role="status" aria-live="polite" hidden>' in note
    assert DAILY_LIMIT_RESET in note


def test_daily_limit_dialog_script_contract():
    source = js_source()

    # Only a 429 carrying the exact code opens it.
    assert ('if ((code === "anonymous_daily_limit_reached" || code === "daily_limit_reached" ||\n'
            '         code === "account_processing_limit_reached") && status !== 429) {') in source
    assert "anonymous_daily_limit_reached: OUTCOME_DAILY_LIMIT" in source
    # The account's own limit is a different outcome, without the anonymous dialog.
    assert "daily_limit_reached: OUTCOME_ACCOUNT_DAILY_LIMIT," in source
    assert not re.search(r"OUTCOME_ACCOUNT_DAILY_LIMIT = \{[^}]*dialog", source)
    # Feature-detected, opened once, focus on Got it.
    assert 'typeof limitDialog.showModal !== "function"' in source
    assert "if (!limitDialog.open) limitDialog.showModal();" in source
    assert "limitDialogOk.focus();" in source
    # Escape is the cancel event: its default is prevented and one function closes.
    cancel = source[source.index('limitDialog.addEventListener("cancel"'):]
    cancel = cancel[: cancel.index("});")]
    assert "event.preventDefault();" in cancel and "closeLimitDialog();" in cancel
    assert 'limitDialogOk.addEventListener("click", closeLimitDialog);' in source
    assert "if (event.target === limitDialog) closeLimitDialog();" in source
    close = source[source.index("function closeLimitDialog()"):]
    close = close[: close.index("\n  }")]
    assert "input.focus({ preventScroll: true });" in close
    # A settled send never pulls focus out of the open dialog.
    assert source.count(".then(focusComposer);") == 3
    assert "if (!inFlight && !limitDialogOpen()) input.focus({ preventScroll: true });" in source
    # No client-side counter or countdown: the server's 429 is the only
    # authority. After it, sending pauses on this page until the documented
    # 00:00 UTC reset; the device clock is read only to find that moment.
    region = source[source.index("// ---- daily-limit dialog"):source.index("function restoreDraft")]
    for forbidden in ("Date(", "setInterval", "countdown", "remaining", "localStorage", "sessionStorage"):
        assert forbidden not in region, forbidden
    assert region.count("Date.now()") == 1
    assert "return DAY_MS - (Date.now() % DAY_MS) + 1000;" in region
    assert "limitHoldTimer = setTimeout(releaseDailyLimit, msUntilUtcReset());" in region
    # Every way to send checks the pause (and, since 2026-12-05, a Space conversation still being created); the
    # rejected rows are removed.
    assert "if (!text || inFlight || limitHeld || creationHolds()) return;" in source
    assert "if (inFlight || limitHeld || creationHolds() || failedExchange !== exchange) return;" in source
    assert "if (inFlight || limitHeld || creationHolds()) return;" in source
    assert "actionBtn.disabled = limitHeld || creationHolds() || input.value.trim().length === 0;" in source
    reject = region[region.index("function rejectForDailyLimit"):]
    assert "restoreDraft(exchange);" in reject and "removeChild(rows[i])" in reject


def test_daily_limit_dialog_styles():
    css = (FRONTEND / "app.css").read_text(encoding="utf-8")
    block = css[css.index("/* ---------------- Daily-limit dialog"):]

    assert ".limit-dialog {" in block and "width: min(400px, calc(100vw - 2 * var(--rail)));" in block
    assert "max-height: calc(100dvh - 32px);" in block and "overflow: auto;" in block
    ok = block[block.index(".limit-dialog-ok {"):]
    assert "min-height: 44px;" in ok[: ok.index("}")]
    reduced = block[block.index("@media (prefers-reduced-motion: reduce)"):]
    assert ".limit-dialog[open] { animation: none; }" in reduced
    for token in ("var(--panel)", "var(--ink)", "var(--muted)", "var(--line)", "var(--radius)",
                  "var(--shadow)", "var(--blue)", "var(--font-ui)"):
        assert token in block, token


# --- syntax highlighting ---------------------------------------------------------------------------


def rgb(value: str) -> tuple[int, int, int]:
    return tuple(int(part) for part in re.findall(r"\d+", value)[:3])


def contrast(color: tuple[int, int, int], background: str) -> float:
    def lum(c):
        def channel(v):
            v = v / 255
            return v / 12.92 if v <= 0.03928 else ((v + 0.055) / 1.055) ** 2.4
        r, g, b = (channel(v) for v in c)
        return 0.2126 * r + 0.7152 * g + 0.0722 * b
    bg = tuple(int(background[i:i + 2], 16) for i in (1, 3, 5))
    hi, lo = sorted((lum(color), lum(bg)), reverse=True)
    return (hi + 0.05) / (lo + 0.05)


def rendered_code(browser_results, name):
    return step(scenario(browser_results, name), "rendered")


@pytest.mark.parametrize("name", CODE_SCENARIOS)
def test_known_languages_get_restrained_visible_token_colors(browser_results, name):
    blocks = {b["language"]: b for b in rendered_code(browser_results, name)["code"]}
    assert set(blocks) == set(CODE_SOURCES)
    for language in HIGHLIGHTED_LANGUAGES:
        block = blocks[language]
        assert block["highlighted"] is True and block["spans"] > 0, language
        # Only token spans with classes: no other element or attribute.
        assert set(block["tags"]) == {"span"} and set(block["attrs"]) == {"class"}, language
    for language, classes in {
        "python": {"hljs-keyword", "hljs-string", "hljs-comment"},
        "javascript": {"hljs-keyword", "hljs-string", "hljs-comment", "hljs-number"},
        "sql": {"hljs-keyword", "hljs-number"},
        "json": {"hljs-attr", "hljs-string", "hljs-number"},
        "html": {"hljs-tag", "hljs-name", "hljs-attr", "hljs-string"},
    }.items():
        assert classes <= set(blocks[language]["colors"]), (language, blocks[language]["colors"])
    # Keywords, strings, comments and plain code are visibly different colors.
    python = blocks["python"]
    distinct = {python["colors"]["hljs-keyword"], python["colors"]["hljs-string"],
                python["colors"]["hljs-comment"], python["plainColor"]}
    assert len(distinct) == 4, python["colors"]
    # Every rendered token color stays readable on the code background.
    for language in HIGHLIGHTED_LANGUAGES:
        for token, color in blocks[language]["colors"].items():
            assert contrast(rgb(color), CODE_BACKGROUND) >= 4.5, (language, token, color)


@pytest.mark.parametrize("name", CODE_SCENARIOS)
def test_highlighting_never_changes_the_code_text(browser_results, name):
    for block in rendered_code(browser_results, name)["code"]:
        assert block["text"] == CODE_SOURCES[block["language"]], block["language"]


@pytest.mark.parametrize("name", CODE_SCENARIOS)
def test_unknown_and_unlabeled_fences_stay_readable_plain_code(browser_results, name):
    blocks = {b["language"]: b for b in rendered_code(browser_results, name)["code"]}
    for language in ("foobarlang", ""):
        assert blocks[language]["highlighted"] is False and blocks[language]["spans"] == 0
        assert blocks[language]["text"] == CODE_SOURCES[language]


@pytest.mark.parametrize("name", CODE_SCENARIOS)
def test_inline_code_and_prose_are_not_highlighted(browser_results, name):
    snap = rendered_code(browser_results, name)
    assert snap["inlineCode"] == [{"text": "code", "spans": 0, "highlighted": False}]
    assert snap["prose"] == [
        "Here is the Python version.",
        "Inline code stays plain. This explanation remains normal prose outside the code block.",
    ]


@pytest.mark.parametrize("name", CODE_SCENARIOS)
def test_script_looking_code_is_displayed_and_never_executed(browser_results, name):
    snap = rendered_code(browser_results, name)
    assert snap["page"]["scripts"] == 0 and snap["page"]["images"] == 0
    assert snap["page"]["alerts"] == [] and snap["page"]["executed"] is False
    html_block = next(b for b in snap["code"] if b["language"] == "html")
    assert html_block["text"] == CODE_SOURCES["html"]


@pytest.mark.parametrize("name", CODE_SCENARIOS)
def test_copy_returns_the_original_reply_text(browser_results, name):
    assert scenario(browser_results, name)["copied"] == [CODE_REPLY]


# --- the account link ------------------------------------------------------------------------------

def test_an_accounts_deployment_links_to_the_account_pages_without_any_request(browser_results):
    result = scenario(browser_results, "accounts_offered")
    loaded = step(result, "loaded")
    assert loaded["links"] == [{"href": "/account", "text": "Account", "target": None}]
    assert loaded["requestCount"] == 0                       # Plain navigation: nothing is asked.
    # No plan is claimed before the server has said which one applies; once the account answer has established a
    # signed-in account (Phase 4C.3: with or without Spaces), its plan is asked for exactly once.
    assert loaded["plan"] == "Adults 18+"
    assert result["planRequests"] == [{"url": "/api/account/entitlements", "method": "GET"}]
    # The two plan refusals say where the plan is shown; nothing from the response is shown.
    refused = step(result, "mode-refused")["assistants"][0]["notes"]
    assert [n["text"] for n in refused] == [
        "That reasoning mode isn't part of this account's plan. Account shows your plan."]
    files = step(result, "files-refused")["assistants"][-1]["notes"]
    assert [n["text"] for n in files] == ["Files aren't part of this account's plan. Account shows your plan."]


def test_without_the_accounts_mark_the_page_has_no_account_link(browser_results):
    result = scenario(browser_results, "success_no_account_link")
    assert step(result, "loaded") == {"label": "loaded", "plan": "Free · adults 18+", "links": [], "requestCount": 0}
    index = INDEX_HTML.read_text(encoding="utf-8")
    assert index.count('href="/account"') == 1 and '<template id="account-link-template">' in index
    assert "data-kalillac-accounts" not in index            # A release marks the page; the source never does.


# --- Spaces: saved conversations ----------------------------------------------------------------

SPACE_A = "11111111-1111-4111-8111-111111111111"
SPACE_B = "22222222-2222-4222-8222-222222222222"
CONV_A = "33333333-3333-4333-8333-333333333333"
CONV_B = "44444444-4444-4444-8444-444444444444"
UUID_RE = re.compile(r"^[0-9a-f]{8}-[0-9a-f]{4}-4[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}$")


def spaces_requests(result):
    return [(r["method"] or "GET", r["url"], r["body"]) for r in result["requests"]]


def test_the_appearance_dialog_changes_the_page_and_keeps_one_word_in_this_browser(browser_results):
    """Phase 4C.1: Light, Dark or System from the footer's Appearance button. The choice applies at once, is kept as
    the single word "light" or "dark" (System keeps nothing), moves with the arrow keys as a radio group does, and
    sends nothing; the navy header is the same in both appearances."""
    result = scenario(browser_results, "appearance_dialog_1280x800")
    start, opened, dark, light, system, closed = (step(result, label) for label in
                                                  ("start", "opened", "dark", "light", "system", "closed"))
    assert (start["theme"], start["choice"], start["stored"], start["keys"]) == ("light", "system", None, 0)
    assert start["headerBackground"] == "rgb(5, 13, 42)" and start["paper"] == "rgb(245, 247, 251)"
    assert opened["open"] and opened["focus"] == "system"
    assert opened["checked"] == [["light", "false", -1], ["dark", "false", -1], ["system", "true", 0]]
    assert opened["role"] == ["radiogroup", "appearance-dialog-title"]
    assert (dark["theme"], dark["choice"], dark["stored"], dark["keys"]) == ("dark", "dark", "dark", 1)
    assert dark["checked"] == [["light", "false", -1], ["dark", "true", 0], ["system", "false", -1]]
    # The surfaces really change (a designed dark palette), and the header does not.
    assert dark["paper"] == "rgb(7, 13, 31)" and dark["ink"] == "rgb(238, 243, 255)" and dark["panel"] == "rgb(16, 27, 54)"
    assert dark["headerBackground"] == start["headerBackground"] and dark["colorScheme"] == "dark"
    assert (light["theme"], light["choice"], light["stored"], light["keys"], light["focus"]) == ("light", "light", "light", 1, "light")
    assert light["paper"] == start["paper"]
    assert (system["theme"], system["choice"], system["stored"], system["keys"], system["focus"]) == ("light", "system", None, 0, "system")
    assert not closed["open"] and closed["focus"] == "appearance-btn"
    assert all(s_["requestCount"] == 0 for s_ in (start, opened, dark, light, system, closed))
    assert result["requests"] == []


PLACEHOLDER_COLOURS = {"light": "rgb(93, 107, 132)", "dark": "rgb(150, 166, 198)"}


def placeholder_fields(result, label, theme):
    """The placeholders on screen at one step, each read from its ::placeholder pseudo-element: an explicit colour at
    full opacity, at least 4.5:1 against the field behind it."""
    state = step(result, label)
    assert state["theme"] == theme, (label, state["theme"])
    for field in state["fields"]:
        assert field["colour"] == PLACEHOLDER_COLOURS[theme] and field["opacity"] == 1, (label, field)
        assert field["contrast"] >= 4.5, (label, field)
    return {field["id"]: field for field in state["fields"]}


@pytest.mark.parametrize("name", ["spaces_placeholders_1280x800", "spaces_placeholders_360x640"])
def test_spaces_placeholders_have_text_contrast_in_light_and_dark(browser_results, name):
    """Phase 4C.1 corrections: "Name a new Space" and "Conversation title (optional)" had no placeholder rule of their
    own and fell back to the browser's grey, 3.7:1 on the dark field. Measured here from the pseudo-element (a
    text-node walk never sees a placeholder), on a desktop and on a phone, in both appearances; the search field too."""
    result = scenario(browser_results, name)
    for label, theme, placeholder in (("list-light", "light", "Name a new Space"), ("list-dark", "dark", "Name a new Space"),
                                      ("conversations-dark", "dark", "Conversation title (optional)"),
                                      ("conversations-light", "light", "Conversation title (optional)")):
        fields = placeholder_fields(result, label, theme)
        assert fields["spaces-new-name"]["placeholder"] == placeholder, label
        assert fields["spaces-new-name"]["background"] == ([16, 27, 54] if theme == "dark" else [255, 255, 255]), label
        if label.startswith("list"):
            assert fields["spaces-search-input"]["placeholder"] == "Search Spaces…"
    # The measured values themselves (the dark one was 3.7 before the correction).
    assert placeholder_fields(result, "list-dark", "dark")["spaces-new-name"]["contrast"] >= 6.9
    assert placeholder_fields(result, "conversations-dark", "dark")["spaces-new-name"]["contrast"] >= 6.9
    assert placeholder_fields(result, "list-light", "light")["spaces-new-name"]["contrast"] >= 5.3
    # The choice made to measure was put back: nothing is left in this browser.
    assert step(result, "stored")["keys"] == 0 and step(result, "stored")["value"] is None


def test_the_space_instructions_placeholder_has_text_contrast_in_light_and_dark(browser_results):
    result = scenario(browser_results, "spaces_placeholder_instructions_1280x800")
    for label, theme in (("instructions-light", "light"), ("instructions-dark", "dark")):
        fields = placeholder_fields(result, label, theme)
        assert fields["spaces-edit-field"]["placeholder"].startswith("For example: I’m preparing a product launch."), label


def test_choosing_a_space_conversation_over_a_temporary_one_asks_first(browser_results):
    """Phase 4B: opening a Space conversation replaces the temporary conversation on screen, which can't be reopened.
    The page asks first (Cancel focused); Cancel keeps the conversation and the draft and asks the server nothing,
    for an existing conversation and for a new one; confirming opens it, and the draft stays in the box."""
    result = scenario(browser_results, "spaces_leave_temporary")
    temporary, draft = ["A temporary question"], "An unsent draft"
    for label in ("asked", "asked-new"):
        asked = step(result, label)
        assert asked["leaveOpen"] and asked["focus"] == "leave-dialog-cancel" and asked["spacesOpen"], asked
        assert asked["users"] == temporary and asked["composer"] == draft and not asked["barShown"], asked
    for label in ("kept", "kept-new"):
        kept = step(result, label)
        assert not kept["leaveOpen"] and kept["spacesOpen"] and not kept["barShown"], kept
        assert kept["users"] == temporary and kept["composer"] == draft, kept
    # Cancel asked the server nothing: no conversation read and no conversation created.
    assert step(result, "kept-new")["requestCount"] == step(result, "asked")["requestCount"]
    opened = step(result, "opened")
    assert not opened["leaveOpen"] and not opened["spacesOpen"] and opened["barShown"], opened
    assert opened["users"] == ["Earlier question"] and opened["composer"] == draft, opened
    calls = spaces_requests(result)
    assert [(method, url) for method, url, _ in calls if url.startswith("/api/spaces")] == [
        ("GET", "/api/spaces?limit=1"), ("GET", "/api/spaces?limit=50"),
        ("GET", f"/api/spaces/{SPACE_A}/conversations?limit=50"),
        ("GET", f"/api/spaces/{SPACE_A}/conversations/{CONV_A}?limit=100")]


def test_the_space_confirmation_tells_the_truth_about_attachments_and_the_format(browser_results):
    """Phase 4B corrections: the confirmation says the typed text stays and attached files and a chosen format are
    cleared from the message box, files already in the account not deleted -- and that is what happens. Cancel keeps
    the conversation, the draft, the attachment and the format."""
    result = scenario(browser_results, "spaces_files_leave_temporary")
    before, asked, kept, opened = (step(result, label) for label in ("before", "asked", "kept", "opened"))
    assert before["attachments"] == ["budget.xlsx"] and before["format"] and before["draft"] == "An unsent draft"
    assert asked["dialogText"] == (
        "Opening a Space conversation replaces the temporary conversation on this screen. It isn’t moved into the Space "
        "or saved, and it can’t be reopened. Your attached file and the Word document format you chose will be cleared "
        "from the message box. Files already in your account aren’t deleted. The text you’ve typed stays in the message box.")
    assert asked["leaveOpen"] and not asked["barShown"]
    for state in (asked, kept):
        assert state["users"] == ["A temporary question"], state
        assert (state["attachments"], state["format"], state["draft"]) == (
            before["attachments"], before["format"], before["draft"]), state
    assert not kept["leaveOpen"] and kept["spacesOpen"] and not kept["barShown"]
    assert opened["barShown"] and not opened["leaveOpen"] and opened["users"] == ["Earlier question"]
    assert opened["draft"] == "An unsent draft" and opened["attachments"] == [] and opened["format"] is None
    # Nothing was deleted: no DELETE; the only file requests are the page's own probe on load and the upload.
    assert not any(r.startswith("DELETE") for r in opened["requests"]), opened["requests"]
    assert [r for r in opened["requests"] if "/api/files" in r] == ["GET /api/files", "POST /api/files"], opened["requests"]


# ---- Phase 4B final corrections: serialized Space transitions (policy A) ---------------------------------------
# One transition at a time, with its own operation: while it is pending no other conversation can be chosen, Start
# and the confirmation are refused, and only its own answer can enter a Space -- unless the Spaces dialog was closed,
# which abandons it. Overlapping transition requests cannot happen under this policy, so there is no second response
# order to test; the request counts below prove it. Responses are scripted and released by name (deterministic).

SPACES_BASE = f"/api/spaces/{SPACE_A}/conversations"


def transition_steps(result):
    return {s_["label"]: s_ for s_ in result["steps"] if "busy" in s_}


def space_calls(state):
    return [r for r in state["requests"] if r.startswith(("GET /api/spaces/", "POST /api/spaces/"))]


def test_repeated_start_sends_one_creation_and_enters_it(browser_results):
    states = transition_steps(scenario(browser_results, "spaces_start_twice"))
    pending, entered = states["pending"], states["entered"]
    # Three Starts while the first is pending: exactly one POST, and the dialog says it is busy.
    assert space_calls(pending) == [f"GET {SPACES_BASE}?limit=50", f"POST {SPACES_BASE}"], pending["requests"]
    assert pending["busy"] == "true" and pending["startMarked"] == "true" and pending["status"] == "Creating conversation…"
    assert entered["barShown"] and not entered["spacesOpen"] and entered["busy"] is None
    assert space_calls(entered) == space_calls(pending)                      # Nothing more was asked.


def test_confirming_again_while_creating_is_refused(browser_results):
    states = transition_steps(scenario(browser_results, "spaces_confirm_twice_while_creating"))
    asked, pending, entered = states["asked"], states["pending"], states["entered"]
    assert asked["leaveOpen"] and asked["users"] == ["A temporary question"]
    # Confirmed twice and Start pressed again while the creation is pending: one POST, no second confirmation.
    assert not pending["leaveOpen"] and pending["busy"] == "true"
    assert [r for r in pending["requests"] if r.startswith("POST /api/spaces/")] == [f"POST {SPACES_BASE}"]
    assert pending["users"] == ["A temporary question"]                     # Still on screen until it is entered.
    assert entered["barShown"] and [r for r in entered["requests"] if r.startswith("POST /api/spaces/")] == [
        f"POST {SPACES_BASE}"]


def test_another_conversation_cannot_be_chosen_while_one_is_opening(browser_results):
    states = transition_steps(scenario(browser_results, "spaces_other_conversation_while_opening"))
    pending, entered = states["pending"], states["entered"]
    # A, then B, then A again while A's read is pending: only A is read (B's read is never sent).
    assert space_calls(pending) == [f"GET {SPACES_BASE}?limit=50", f"GET {SPACES_BASE}/{CONV_A}?limit=100"]
    assert pending["itemsMarked"] == 2 and pending["busy"] == "true" and pending["status"] == "Opening…"
    assert entered["barShown"] and entered["users"] == ["Plan question"] and "Plan" in entered["barText"]
    assert space_calls(entered) == space_calls(pending)


@pytest.mark.parametrize("name,failed_call,then,retry_call,said", [
    ("spaces_open_fails", f"GET {SPACES_BASE}/{CONV_B}?limit=100", [], f"GET {SPACES_BASE}/{CONV_A}?limit=100",
     "Kalillac couldn't load your Spaces. Please try again."),
    # A 500 may have created it (Spaces conversation integrity, 2026-12-05): said as unconfirmed, never as refused, and
    # (lifecycle completion) the Space's list is read again and shown before another creation is made.
    ("spaces_create_fails", f"POST {SPACES_BASE}", [f"GET {SPACES_BASE}?limit=50"], f"POST {SPACES_BASE}",
     "Kalillac couldn't confirm that the new conversation was created. "
     "Check this Space's conversations before you create another."),
])
def test_a_failed_transition_keeps_the_temporary_work_and_the_next_one_works(browser_results, name, failed_call,
                                                                            then, retry_call, said):
    states = transition_steps(scenario(browser_results, name))
    failed, entered = states["failed"], states["entered"]
    assert failed["status"] == said
    assert failed["users"] == ["A temporary question"] and failed["draft"] == "An unsent draft"
    assert not failed["barShown"] and failed["busy"] is None and failed["startMarked"] is None   # The operation ended.
    assert space_calls(failed)[-1 - len(then):] == [failed_call] + then
    assert space_calls(failed).count(failed_call) == 1
    assert entered["barShown"] and entered["draft"] == "An unsent draft"
    assert space_calls(entered)[len(space_calls(failed)):] == [retry_call]


def test_closing_the_spaces_dialog_abandons_a_pending_read(browser_results):
    states = transition_steps(scenario(browser_results, "spaces_close_while_opening"))
    escaped, pending, closed, late, entered = (states[k] for k in ("escaped", "pending", "closed", "late-answer", "entered"))
    # Escape on the confirmation is Cancel: nothing was read and the temporary work is on screen.
    assert not escaped["leaveOpen"] and escaped["spacesOpen"] and space_calls(escaped) == [f"GET {SPACES_BASE}?limit=50"]
    assert escaped["users"] == ["A temporary question"] and escaped["draft"] == "An unsent draft"
    # After cancelling and quickly reopening the confirmation, the confirmed read is pending...
    assert pending["busy"] == "true" and space_calls(pending)[-1] == f"GET {SPACES_BASE}/{CONV_A}?limit=100"
    # ... the Spaces dialog closes (Escape): the operation is abandoned...
    assert not closed["spacesOpen"] and closed["busy"] is None and not closed["barShown"]
    # ... and its answer, arriving afterwards, enters nothing: the temporary conversation and draft are untouched.
    assert not late["barShown"] and late["users"] == ["A temporary question"] and late["draft"] == "An unsent draft"
    # Opened again, the dialog chooses and enters another conversation normally (one read for it).
    assert entered["barShown"] and entered["users"] == ["Budget question"]
    assert space_calls(entered)[-1] == f"GET {SPACES_BASE}/{CONV_B}?limit=100"
    assert sum(1 for r in space_calls(entered) if "/conversations/" in r) == 2


# ---- composer selections (Codex: an attachment or a chosen format was cleared without confirmation) ------------

@pytest.mark.parametrize("name,asks,title,text", [
    ("spaces_files_select_nothing", False, None, None),
    ("spaces_files_select_draft", False, None, None),
    ("spaces_files_select_attachment", True, "Clear your file selections?",
     "Your attached file will be cleared from the message box. Files already in your account aren’t deleted."),
    ("spaces_files_select_format", True, "Clear your file selections?",
     "The Word document format you chose will be cleared from the message box. Files already in your account aren’t deleted."),
    ("spaces_files_select_everything", True, "Clear your file selections?",
     "Your attached file and the Word document format you chose will be cleared from the message box. Files already "
     "in your account aren’t deleted. The text you’ve typed stays in the message box."),
    ("spaces_failed_exchange_leave", True, "Leave this temporary conversation?",
     "Opening a Space conversation replaces the temporary conversation on this screen. It isn’t moved into the Space "
     "or saved, and it can’t be reopened. The text you’ve typed stays in the message box."),
])
def test_what_a_transition_would_clear_is_confirmed_and_kept_on_cancel(browser_results, name, asks, title, text):
    states = transition_steps(scenario(browser_results, name))
    entered = states["entered"]
    if not asks:
        # Nothing would be lost (an empty chat, or a draft, which is kept): no confirmation; the draft stays.
        assert "kept" not in states and entered["barShown"]
        assert entered["draft"] == ("Only a draft" if name.endswith("draft") else "")
        return
    asked, kept = states["asked"], states["kept"]
    assert asked["leaveOpen"] and (asked["dialogTitle"], asked["dialogText"]) == (title, text), asked
    # Cancel keeps everything: the conversation, the draft, the attachment and the format; nothing was read.
    for key in ("users", "attachments", "format", "draft"):
        assert kept[key] == asked[key], (key, kept)
    assert not kept["barShown"] and not any("/conversations/" in r for r in space_calls(kept))
    # Confirmed: the Space conversation opens, the typed text stays, attachments and format are cleared, and no file is
    # deleted (no DELETE; the only file requests are the page's own probe and the upload).
    assert entered["barShown"] and entered["users"] == ["Plan question"] and entered["draft"] == asked["draft"]
    assert entered["attachments"] == [] and entered["format"] is None
    assert not any(r.startswith("DELETE") for r in entered["requests"])
    assert [r for r in entered["requests"] if "/api/files" in r] in ([], ["GET /api/files"], ["GET /api/files", "POST /api/files"])


def test_a_saved_conversation_opens_sends_with_a_key_and_leaves(browser_results):
    result = scenario(browser_results, "spaces_open_send_leave")
    loaded = step(result, "loaded")
    assert loaded["button"] == ["My Spaces"] and loaded["requestCount"] == 1 and not loaded["barShown"]
    assert loaded["sessionStatusShown"] and loaded["eraseShown"]
    # Only well-formed ids are listed; a name is text, never markup.
    listed = step(result, "listed")
    assert listed["dialogOpen"] and listed["title"] == "My Spaces" and not listed["back"]
    assert listed["items"] == ["Research1 conversation", "<img src=x onerror=alert(1)>0 conversations"]
    space = step(result, "space")
    assert space["title"] == "Research" and space["back"] and space["items"] == ["Plan2 messages"]
    # Opened: the saved messages are on screen, the page says they are saved, and the temporary-session
    # controls are gone.
    opened = step(result, "opened")
    assert not opened["dialogOpen"] and opened["barShown"]
    assert opened["barText"] == ("Space: Research, conversation: Plan Saved to your account Conversations "
                                 "New conversation Exit Space")
    assert opened["save"] == ["saved", "Saved to your account", "status", True]      # What the server returned.
    assert not opened["sessionStatusShown"] and not opened["eraseShown"]
    snap = step(result, "opened")
    view = [s_ for s_ in result["steps"] if s_["label"] == "opened" and "users" in s_][0]
    assert view["users"] == ["Earlier question"]
    assert view["assistants"][0]["text"].startswith("Earlier answer")
    assert "<script" not in view["assistants"][0]["html"] and "<strong>answer</strong>" in view["assistants"][0]["html"]
    assert view["assistants"][0]["actions"] == ["Copy"]              # A saved answer: no Retry.
    del snap
    # The send goes to that conversation with a fresh key and nothing else: no history, session, files or mode.
    sent = [s_ for s_ in result["steps"] if s_["label"] == "sent"][0]
    assert sent["users"] == ["Earlier question", "New question"]
    assert sent["assistants"][-1]["text"].strip() == "Saved reply." and sent["assistants"][-1]["actions"] == ["Copy"]
    calls = spaces_requests(result)
    assert calls[:4] == [
        ("GET", "/api/spaces?limit=1", None), ("GET", "/api/spaces?limit=50", None),
        ("GET", f"/api/spaces/{SPACE_A}/conversations?limit=50", None),
        ("GET", f"/api/spaces/{SPACE_A}/conversations/{CONV_A}?limit=100", None)]
    method, url, body = calls[4]
    assert (method, url) == ("POST", f"/api/spaces/{SPACE_A}/conversations/{CONV_A}/messages")
    assert set(body) == {"message", "client_request_id"} and body["message"] == "New question"
    assert UUID_RE.match(body["client_request_id"])
    # Leaving: a new temporary conversation, and every temporary-session control back.
    left = step(result, "left")
    assert not left["barShown"] and left["sessionStatusShown"] and left["eraseShown"] and left["button"] == ["My Spaces"]
    after = [s_ for s_ in result["steps"] if s_["label"] == "left" and "users" in s_][0]
    assert after["users"] == [] and after["emptyShown"] and len(result["requests"]) == 5


def test_a_retried_space_message_keeps_its_key_and_the_next_message_gets_a_new_one(browser_results):
    result = scenario(browser_results, "spaces_retry_keeps_the_key")
    failed = step(result, "failed")["assistants"][-1]
    assert "RAW-SECRET" not in str(failed)
    posts = [body for method, url, body in spaces_requests(result) if method == "POST"]
    assert [b["message"] for b in posts] == ["Question", "Question", "Another", "Another"]
    keys = [b["client_request_id"] for b in posts]
    assert keys[0] == keys[1] and keys[2] == keys[3] and keys[0] != keys[2]   # Retry, stopped or failed, reuses it.
    assert all(UUID_RE.match(k) for k in keys)
    retried = step(result, "retried")
    assert retried["assistants"][-1]["text"].strip() == "Saved once." and retried["assistants"][-1]["actions"] == ["Copy"]
    assert step(result, "after-stop")["assistants"][-1]["text"].strip() == "Second."


def test_creating_a_space_and_a_conversation_opens_it_without_loading(browser_results):
    result = scenario(browser_results, "spaces_create")
    empty = step(result, "empty")
    assert empty["items"] == [] and empty["status"] == "Create your first Space: give it a name below."
    created = step(result, "created-space")
    assert created["title"] == "Trip" and created["status"] == "No conversations yet. Choose New conversation to start one."
    opened = step(result, "created-conversation")
    assert not opened["dialogOpen"] and opened["barShown"]
    # A new conversation holds nothing yet: the bar promises nothing is "saved", only that saving is automatic.
    assert opened["barText"] == "Space: Trip Saves automatically Conversations New conversation Exit Space"
    assert opened["save"] == ["auto", "Saves automatically", "status", True]
    assert spaces_requests(result) == [
        ("GET", "/api/spaces?limit=1", None), ("GET", "/api/spaces?limit=50", None),
        ("POST", "/api/spaces", {"name": "Trip", "instructions": ""}),
        ("GET", f"/api/spaces/{SPACE_B}/conversations?limit=50", None),
        ("POST", f"/api/spaces/{SPACE_B}/conversations", {})]


def test_a_conversation_is_renamed_with_its_version_and_deleting_the_open_one_leaves_it(browser_results):
    result = scenario(browser_results, "spaces_conversations_edit")
    editing = step(result, "editing")
    assert editing["rows"] == ["Plan", "Notes"]
    # Phase 5: each conversation has its own options button, named for it; the optional title field and New
    # conversation stay in view.
    assert (editing["mode"], editing["menus"], editing["newShown"]) == ("space", 2, True)
    assert editing["menuNames"] == ["Options for Plan", "Options for Notes"]
    renaming = step(result, "renaming")
    # Nothing is read or sent until Rename is pressed; the field starts with the title and has focus.
    assert (renaming["askTitle"], renaming["field"], renaming["focused"]) == ("Rename conversation", "Plan", True)
    renamed = step(result, "renamed")
    assert renamed["rows"] == ["Launch plan", "Notes"] and renamed["bar"] == "Launch plan"
    assert not renamed["asking"] and renamed["focusedMenu"]          # Focus back on that conversation's options.
    confirm = step(result, "confirm-delete")
    assert confirm["askTitle"] == "Delete conversation" and confirm["tone"] == "danger"
    assert confirm["text"] == "Delete “Launch plan”? This can’t be undone."
    assert confirm["buttons"] == ["Cancel", "Delete conversation"] and confirm["focused"] == "Cancel"
    deleted = step(result, "deleted")
    assert deleted["rows"] == ["Notes"] and not deleted["barShown"] and not deleted["asking"]
    writes = [(m, u, b) for m, u, b in spaces_requests(result) if m in ("PATCH", "DELETE")]
    assert writes == [
        ("PATCH", f"/api/spaces/{SPACE_A}/conversations/{CONV_A}", {"title": "Launch plan", "expected_version": 2}),
        ("DELETE", f"/api/spaces/{SPACE_A}/conversations/{CONV_A}", None)]


def test_a_space_is_renamed_given_instructions_and_deleted_with_its_version(browser_results):
    result = scenario(browser_results, "spaces_manage")
    view = step(result, "space-view")
    # Phase 5: the Space page -- its options menu (Rename, Delete Space), its two tabs, New conversation.
    assert view["tabs"] == ["Conversations (selected)", "Instructions"] and view["menu"] and view["mode"] == "space"
    assert view["newShown"] and view["listShown"] and not view["asking"]
    renaming = step(result, "renaming")
    # Renaming is asked in its own dialog, over the Space page, with the name the server holds now.
    assert renaming["asking"] and renaming["askTitle"] == "Rename Space" and renaming["askTone"] == "normal"
    assert renaming["field"] == "Research" and renaming["buttons"] == ["Cancel", "Rename"]
    # The Instructions tab: the conversations and New conversation step aside.
    for label in ("instructions", "conflict"):
        editing = step(result, label)
        assert editing["mode"] == "space-edit" and not editing["newShown"] and not editing["listShown"], label
        assert editing["tabs"] == ["Conversations", "Instructions (selected)"], label
    for label in ("renamed", "instructions-saved"):
        back = step(result, label)
        assert back["mode"] == "space" and back["newShown"] and back["listShown"] and not back["asking"], label
    renamed = step(result, "renamed")
    # The dialog, the open conversation's bar and the status follow the server's answer.
    assert (renamed["title"], renamed["barName"], renamed["status"]) == ("Research 2026", "Research 2026", "Renamed.")
    assert step(result, "instructions")["field"] == "Be brief."
    conflict = step(result, "conflict")
    assert conflict["status"] == "This Space was changed somewhere else. Open it again to see the latest."
    assert conflict["field"] == "Cite sources."                    # Kept for the customer, not overwritten.
    # A failure reads as one; ordinary progress and outcomes do not.
    assert conflict["tone"] == "problem"
    assert [step(result, label)["tone"] for label in ("renamed", "instructions-saved", "deleted")] == [None] * 3
    assert step(result, "instructions-saved")["status"] == "Instructions saved."
    confirm = step(result, "confirm-delete")
    assert confirm["asking"] and confirm["askTitle"] == "Delete Space" and confirm["askTone"] == "danger"
    assert confirm["buttons"] == ["Cancel", "Delete Space"]
    deleted = step(result, "deleted")
    assert deleted["title"] == "My Spaces" and deleted["status"] == "Space deleted." and not deleted["barShown"]
    assert not deleted["asking"]
    writes = [(m, u, b) for m, u, b in spaces_requests(result) if m in ("PATCH", "PUT", "DELETE")]
    assert writes == [
        ("PATCH", f"/api/spaces/{SPACE_A}", {"name": "Research 2026", "expected_version": 3}),
        ("PUT", f"/api/spaces/{SPACE_A}/instructions", {"instructions": "Cite sources.", "expected_version": 4}),
        ("PUT", f"/api/spaces/{SPACE_A}/instructions", {"instructions": "Cite sources.", "expected_version": 5}),
        ("DELETE", f"/api/spaces/{SPACE_A}", None)]
    assert "RAW-SECRET" not in step(result, "deleted-page")["threadText"]


def test_managing_a_space_on_a_phone_keeps_touch_targets_and_fits(browser_results):
    result = scenario(browser_results, "spaces_manage_360x640")
    labels = ["space-view", "renaming", "renamed", "instructions", "conflict", "instructions-saved",
              "confirm-delete", "deleted"]
    for label in labels:
        snap = step(result, label)
        assert snap["viewport"] == 360 and snap["overflow"] <= 0, label
        assert snap["small"] == [], (label, snap["small"])      # every control a 44 px target
        assert snap["placeholderFits"], label                 # "Conversation title (optional)" in full
        assert snap["dialogInView"] and snap["closeInView"], label      # nothing is pushed off the screen
    assert step(result, "conflict")["tone"] == "problem"
    # New conversation is on screen wherever neither the instructions nor a rename/delete question is open (the last
    # step is the list of Spaces, where the create field is the new-Space form).
    assert [step(result, label)["newShown"] for label in labels] == [True, False, True, False, False, True, False, True]


def test_a_space_send_carries_the_chosen_mode_and_a_retry_keeps_it(browser_results):
    result = scenario(browser_results, "spaces_with_modes")
    assert step(result, "in-space")["pickerShown"] is True
    posts = [body for method, url, body in spaces_requests(result) if method == "POST"]
    assert [b["reasoning_mode"] for b in posts] == ["deep", "deep"]           # The retry: same mode, same key.
    assert posts[0]["client_request_id"] == posts[1]["client_request_id"]
    assert set(posts[0]) == {"message", "client_request_id", "reasoning_mode"}
    assert step(result, "retried")["assistants"][-1]["text"].strip() == "Deep answer."


def test_earlier_messages_of_a_long_conversation_load_above_with_their_copy(browser_results):
    result = scenario(browser_results, "spaces_earlier_messages")
    opened = [s_ for s_ in result["steps"] if s_["label"] == "opened" and "users" in s_][0]
    assert opened["users"] == ["Third question"] and step(result, "earlier-shown")["count"] == 1
    expanded = [s_ for s_ in result["steps"] if s_["label"] == "expanded" and "users" in s_][0]
    assert expanded["users"] == ["First question", "Second question", "Third question"]
    assert [a_["text"].strip() for a_ in expanded["assistants"]] == ["First answer", "Second answer", "Third answer"]
    after = step(result, "earlier-after")
    assert after["count"] == 0 and after["copies"] == 3            # No more pages; each answer has Copy.
    assert spaces_requests(result)[-1] == (
        "GET", f"/api/spaces/{SPACE_A}/conversations/{CONV_A}?limit=100&before_seq=5", None)


def test_an_account_that_may_not_use_spaces_sees_no_spaces_control(browser_results):
    result = scenario(browser_results, "spaces_not_offered")
    loaded = step(result, "loaded")
    assert loaded["button"] == [] and loaded["requestCount"] == 1 and not loaded["barShown"]
    calls = spaces_requests(result)
    assert calls[0] == ("GET", "/api/spaces?limit=1", None) and calls[1][1] == "/api/chat"
    assert step(result, "idle")["assistants"][0]["text"].strip() == "Answer."


def test_the_phone_header_fits_the_logo_the_buttons_and_the_status(browser_results):
    header = step(scenario(browser_results, "spaces_header_360x640"), "header")
    assert header["viewport"] == 360 and header["scrollWidth"] <= 360
    assert header["logoRight"] <= header["endLeft"] and header["endRight"] <= 360 and header["buttonRight"] <= 360
    # The words stay for assistive technology; the icon stays on screen.
    assert header["statusText"].startswith("Temporary session") and header["statusIconShown"]



# --- customer navigation: the account menu and the open Space in the address --------------------------

def test_a_signed_in_account_gets_the_account_menu_and_the_address_follows_the_open_space(browser_results):
    result = scenario(browser_results, "spaces_account_menu")
    loaded = step(result, "loaded")
    # The Spaces answer (200) says the browser is signed in: no further request; the menu replaces the link.
    assert loaded["requestCount"] == 1 and loaded["plainLinks"] == 0 and loaded["menuButton"] == "Account"
    assert loaded["expanded"] == "false" and not loaded["listShown"] and loaded["address"] == ""
    assert loaded["items"] == [["Account settings", "/account"], ["Plan & billing", "/account/billing"],
                               ["Sign out", None]]
    assert step(result, "menu-open")["listShown"] and step(result, "menu-open")["expanded"] == "true"
    assert not step(result, "menu-escaped")["listShown"]
    # Open: the address names the Space and conversation (ids only), and the account links carry them back.
    opened = step(result, "opened")
    ids = f"space={SPACE_A}&conversation={CONV_A}"
    # This page never writes the address or the history: the way back travels in the account links only.
    assert opened["barShown"] and opened["address"] == ""
    assert opened["items"][:2] == [["Account settings", f"/account?{ids}"],
                                   ["Plan & billing", f"/account/billing?{ids}"]]
    # The lists mark what is open now; choosing the open conversation returns to it without a request.
    assert step(result, "relisted")["open"] == [["ResearchOpen now1 conversation", "true"]]
    space_view = step(result, "space-view")
    assert space_view["open"] == [["PlanOpen now2 messages", "true"]]
    returned = step(result, "returned")
    assert not returned["dialogOpen"] and returned["barShown"]
    assert returned["requestCount"] == space_view["requestCount"]
    bar = step(result, "bar-conversations")
    assert bar["dialogOpen"] and bar["title"] == "Research" and bar["back"]
    assert bar["items"] == ["PlanOpen now2 messages"]
    # New conversation: one request, then the new conversation is open and in the address.
    new = step(result, "new-conversation")
    assert new["barShown"] and new["address"] == ""
    assert new["items"][0] == ["Account settings", f"/account?space={SPACE_A}&conversation={CONV_B}"]
    calls = spaces_requests(result)
    assert ("POST", f"/api/spaces/{SPACE_A}/conversations", {}) in calls
    left = step(result, "left")
    assert not left["barShown"] and left["address"] == "" and left["items"][0] == ["Account settings", "/account"]
    refused = step(result, "sign-out-refused")
    assert calls[-1] == ("POST", "/api/account/logout", None)
    assert ["Couldn\u2019t sign out. Try again", None] in refused["items"] and refused["menuButton"] == "Account"



def test_the_footer_states_the_plan_the_server_confirms(browser_results):
    # A signed-in Premium account: its authoritative entitlement, asked once, after the Spaces answer.
    premium = scenario(browser_results, "spaces_account_menu")
    assert step(premium, "loaded")["plan"] == "Kalillac Premium · adults 18+"
    assert premium["planRequests"] == [{"url": "/api/account/entitlements", "method": "GET"}]
    # A signed-in Free account.
    free = scenario(browser_results, "spaces_restore_refused")
    assert step(free, "refused")["plan"] == "Free · adults 18+" and len(free["planRequests"]) == 1
    # Not signed in (the Spaces answer is 401): Free, and no entitlement is asked for.
    signed_out = scenario(browser_results, "spaces_signed_out_accounts")
    assert step(signed_out, "loaded")["plan"] == "Free · adults 18+" and signed_out["planRequests"] == []
    assert step(signed_out, "loaded")["menuButton"] is None

def test_a_space_and_conversation_in_the_address_reopen_once_the_account_confirms_them(browser_results):
    result = scenario(browser_results, "spaces_restore_from_address")
    assert spaces_requests(result) == [
        ("GET", "/api/spaces?limit=1", None), ("GET", f"/api/spaces/{SPACE_A}", None),
        ("GET", f"/api/spaces/{SPACE_A}/conversations/{CONV_A}?limit=100", None)]
    restored = step(result, "restored")
    assert restored["barShown"] and restored["address"] == f"&space={SPACE_A}&conversation={CONV_A}"
    assert step(result, "restored-view")["users"] == ["Earlier question"]
    assert step(result, "restored-bar")["barText"].startswith("Space: Research, conversation: Plan Saved to your account")


def test_an_address_the_account_cannot_open_leaves_the_temporary_chat(browser_results):
    result = scenario(browser_results, "spaces_restore_refused")
    refused = step(result, "refused")
    assert not refused["barShown"] and refused["requestCount"] == 2
    view = step(result, "refused-view")
    assert view["users"] == [] and view["emptyShown"]


def test_my_spaces_from_the_account_pages_opens_the_spaces_list(browser_results):
    result = scenario(browser_results, "spaces_list_from_address")
    listed = step(result, "listed")
    assert listed["dialogOpen"] and listed["address"] == "&spaces=open"      # Read, never rewritten.
    dialog = step(result, "listed-dialog")
    assert dialog["title"] == "My Spaces" and dialog["items"] == ["Research1 conversation"]


def test_new_conversation_beside_an_empty_one_creates_another_and_titles_reach_the_bar(browser_results):
    """Spaces conversation integrity (2026-12-05): New conversation always creates a distinct conversation. The Space's
    empty conversation is never reused (not read, changed or removed), from the dialog or the Space bar."""
    result = scenario(browser_results, "spaces_new_beside_empty")
    view = step(result, "space-view")
    assert view["submit"] == "New conversation" and view["hintShown"] is False
    assert view["placeholder"] == "Conversation title (optional)"
    created = step(result, "created")
    assert created["barShown"] and not created["dialogOpen"]
    calls = spaces_requests(result)
    assert calls[2:4] == [("GET", f"/api/spaces/{SPACE_A}/conversations?limit=50", None),
                          ("POST", f"/api/spaces/{SPACE_A}/conversations", {})]
    assert not any(CONV_A in url for _, url, _ in calls)                     # The empty one: untouched.
    assert created["save"] == ["auto", "Saves automatically", "status", True] and created["requestCount"] == 4
    # New conversation on the (empty) conversation just created: another one, not "already new".
    assert step(result, "new-on-empty") == {"label": "new-on-empty", "focused": "composer-input",
                                            "added": [f"POST /api/spaces/{SPACE_A}/conversations"]}
    assert calls[5][:2] == ("POST", f"/api/spaces/{SPACE_A}/conversations/{CONV_NEW}/messages")
    titled = step(result, "titled")
    assert titled["barText"].startswith("Space: Research, conversation: Plan the product launch Saved to your account")

def test_without_the_spaces_mark_the_page_asks_nothing_about_spaces(browser_results):
    for name, result in browser_results["results"].items():
        if not name.startswith(("spaces_", "reasoning_preferences_space")):
            assert not any("/api/spaces" in r["url"] for r in result["requests"]), name
    index = INDEX_HTML.read_text(encoding="utf-8")
    assert "data-kalillac-spaces" not in index and '<template id="spaces-button-template">' in index


# --- per-block copy -------------------------------------------------------------------------------

BLOCK_COPY_REPLY = ("Here:\n\n```python\ndef add(a, b):\n    return a + b\n```\n\nPlain:\n\n```\n"
                    "x < y && \"q\"\n<script>alert(1)</script>\n```\n\nInline `z` stays.")


def test_each_fenced_block_has_its_own_copy_for_exactly_its_source(browser_results):
    result = scenario(browser_results, "code_block_copy")
    rendered = step(result, "rendered")["assistants"][0]
    html_ = rendered["html"]
    # Two fenced blocks, each wrapped with one header and one control; inline code has none.
    assert html_.count('<div class="code-block">') == 2 and html_.count('class="code-copy"') == 2
    assert html_.count("<pre>") == 2 and "<code>z</code>" in html_
    assert '<span class="code-lang">python</span>' in html_ and '<span class="code-lang"></span>' in html_
    assert 'aria-label="Copy python code"' in html_ and 'aria-label="Copy code"' in html_
    # The script-looking line is text inside the block, never an element.
    assert "<script" not in html_ and "&lt;script&gt;alert(1)&lt;/script&gt;" in html_
    # Each control copies its own block's exact text, without the final line break; then the answer's
    # own Copy still copies the whole stored reply.
    assert result["copied"] == ["def add(a, b):\n    return a + b",
                                'x < y && "q"\n<script>alert(1)</script>',
                                BLOCK_COPY_REPLY]
    done = step(result, "blocks-copied")["assistants"][0]["html"]
    assert done.count("<span>Copied</span>") >= 1
    assert_clean(result)


def test_every_required_language_label_and_alias_is_highlighted(browser_results):
    blocks = rendered_code(browser_results, "highlight_languages")["code"]
    assert [b["language"] for b in blocks] == list(REQUIRED_LANGUAGE_LABELS) + ["foobarlang", ""]
    by_label = {b["language"]: b for b in blocks}
    for label in REQUIRED_LANGUAGE_LABELS:
        block = by_label[label]
        assert block["highlighted"] is True and block["spans"] > 0, label
        assert set(block["tags"]) == {"span"} and set(block["attrs"]) == {"class"}, label
    # Unknown and unlabeled fences still fall back to plain, readable code.
    for label, text in (("foobarlang", "plain text\n"), ("", "unlabeled\n")):
        assert by_label[label]["highlighted"] is False and by_label[label]["spans"] == 0
        assert by_label[label]["text"] == text


def test_the_vendored_bundle_registers_every_required_grammar():
    """Deterministic, browser-free: the bundle defines each grammar it
    registers as grmr_<name> and registers every one under its name."""
    source = HIGHLIGHT_JS.read_text(encoding="utf-8")
    grammars = set(re.findall(r"\bgrmr_(\w+)\s*:", source))
    assert set(REQUIRED_GRAMMARS) <= grammars, set(REQUIRED_GRAMMARS) - grammars
    assert 'Object.keys(Pe)){\nconst n=e.replace("grmr_","").replace("_","-");Ke.registerLanguage(n,Pe[e])}' in source
    # The aliases the browser test relies on are declared by those grammars.
    for alias in ('"py"', '"js"', '"ts"', '"html"', '"sh"', '"c++"', '"c#"', '"md"'):
        assert alias in source, alias


def test_highlighted_code_fits_a_narrow_mobile_viewport(browser_results):
    snap = rendered_code(browser_results, "syntax_highlighting_360x640")
    assert snap["page"]["viewport"] == [360, 640]
    assert snap["page"]["overflowX"] <= 0                      # no page-level horizontal overflow
    assert all(block["preRight"] <= 360 for block in snap["code"])
    # Long lines scroll inside their own block, as before.
    assert any(block["preScrolls"] for block in snap["code"])


def test_vendored_highlightjs_is_the_verified_local_release():
    import hashlib
    assert hashlib.sha256(HIGHLIGHT_JS.read_bytes()).hexdigest() == HIGHLIGHT_JS_SHA256
    assert hashlib.sha256(HIGHLIGHT_LICENSE.read_bytes()).hexdigest() == HIGHLIGHT_LICENSE_SHA256
    source = HIGHLIGHT_JS.read_text(encoding="utf-8")
    assert source.startswith("/*!\n  Highlight.js v11.12.0")
    assert "BSD 3-Clause License" in HIGHLIGHT_LICENSE.read_text(encoding="utf-8")
    for network in ("fetch(", "XMLHttpRequest", "sendBeacon", "import(", "WebSocket", "eval(", "new Function"):
        assert network not in source, network
    assert {p.name for p in HIGHLIGHT_JS.parent.iterdir()} == {"highlight.min.js", "LICENSE"}
    page = INDEX_HTML.read_text(encoding="utf-8")
    tag = '<script src="vendor/highlight/highlight.min.js?v=11.12.0"></script>'
    assert page.count(tag) == 1 and page.index(tag) < page.index('<script src="app.js?v=')


def test_highlighting_keeps_the_sanitizer_boundary():
    source = APP_JS.read_text(encoding="utf-8")
    render = source[source.index("function renderAssistantText"):source.index("function highlightCode")]
    # Highlighting runs after Markdown is sanitized, on the sanitized DOM.
    assert render.index("renderMarkdownSafe(") < render.index("highlightCode(shell.body);")
    block = source[source.index("function highlightCode"):]
    block = block[: block.index("\n  }\n")]
    assert 'container.querySelectorAll("pre > code")' in block           # fenced code only
    assert "hljs.getLanguage(match[1])" in block                          # known labels only
    assert "var source = code.textContent;" in block                      # from the text, not markup
    assert "window.DOMPurify.sanitize(tokens, HIGHLIGHT_PURIFY_CONFIG)" in block
    assert "if (code.textContent === source)" in block and "code.textContent = source;" in block
    config = source[source.index("var HIGHLIGHT_PURIFY_CONFIG"):]
    config = config[: config.index("};")]
    assert 'ALLOWED_TAGS: ["span"]' in config and 'ALLOWED_ATTR: ["class"]' in config
    for automatic in ("highlightAll", "highlightElement", "highlightBlock"):
        assert automatic not in source, automatic


def test_syntax_token_colors_meet_contrast_on_the_code_background():
    css = (FRONTEND / "app.css").read_text(encoding="utf-8")
    block = css[css.index("/* Syntax highlighting (highlight.js token classes)"):]
    block = block[: block.index(".md .hljs-emphasis")]
    colors = set(re.findall(r"(?<![-\w])color: (#[0-9a-f]{6});", block))
    assert len(colors) >= 6, colors
    for color in colors:
        value = tuple(int(color[i:i + 2], 16) for i in (1, 3, 5))
        assert contrast(value, CODE_BACKGROUND) >= 4.5, color
    # Colors only: no font-size, spacing or layout change for highlighted code.
    for property_name in ("font-size", "padding", "margin", "white-space", "display", "overflow"):
        assert property_name + ":" not in block, property_name


def test_embedded_chat_never_messages_its_parent(browser_results):
    """Every scenario runs framed by the runner (its parent window). The chat
    posts nothing to its parent: the homepage workspace has one stable size,
    so there is no resize or handoff signal of any kind."""
    for name, result in browser_results["results"].items():
        assert result["parentMessages"] == [], name

    # Phase 4C.2 final correction: the one generic sign-in/sign-out notice on its same-origin BroadcastChannel is
    # the only send and the only receive; nothing goes to or comes from a parent, frame or other window.
    source = APP_JS.read_text(encoding="utf-8")
    for statement in ('if (authChannel) authChannel.postMessage(AUTH_CHANGED);',
                      'if (ACCOUNTS_OFFERED && authChannel) authChannel.addEventListener("message", onAuthChanged);'):
        assert source.count(statement) == 1, statement
        source = source.replace(statement, "")
    assert "postMessage" not in source
    assert 'addEventListener("message"' not in source


# --- static contract (always runs) -----------------------------------------------------------------


def js_source() -> str:
    # Join adjacent string-literal concatenations so copy split across lines
    # still matches exactly.
    return re.sub(r'"\s*\+\s*\n?\s*"', "", APP_JS.read_text(encoding="utf-8"))


REPOSITORIES = REPO / "candidate" / "kalillac_db" / "repositories"
# Every account error the chat can receive is mapped (A11); none is deferred.
DEFERRED_UNMAPPED: set[str] = set()


def quota_error_codes() -> set[str]:
    """The fixed code of every QuotaError subclass in the repositories, read
    statically (the app raises these as _budget_error(status, defect.code))."""
    import ast

    classes = {}
    for path in REPOSITORIES.glob("*.py"):
        for node in ast.parse(path.read_text(encoding="utf-8")).body:
            if isinstance(node, ast.ClassDef):
                bases = {b.id if isinstance(b, ast.Name) else getattr(b, "attr", None) for b in node.bases}
                code = next((stmt.value.value for stmt in node.body
                             if isinstance(stmt, ast.Assign) and len(stmt.targets) == 1
                             and getattr(stmt.targets[0], "id", None) == "code"
                             and isinstance(stmt.value, ast.Constant)), None)
                classes[node.name] = (bases, code)

    def is_quota_error(name, seen=()):
        if name == "QuotaError":
            return True
        if name not in classes or name in seen:
            return False
        return any(is_quota_error(base, seen + (name,)) for base in classes[name][0])

    codes = set()
    for name, (bases, code) in classes.items():
        if is_quota_error(name):
            # A subclass without its own code inherits its parent's.
            current = name
            while code is None and classes.get(current):
                parents = [b for b in classes[current][0] if b in classes]
                if not parents:
                    break
                current = parents[0]
                code = classes[current][1]
            if code is not None:
                codes.add(code)
    return codes


def backend_error_codes() -> set[str]:
    source = BACKEND.read_text(encoding="utf-8")
    codes = set(re.findall(r'_budget_error\(\s*\d+\s*,\s*"([a-z_]+)"\s*\)', source))
    codes |= set(re.findall(r'"error"\s*:\s*"([a-z_]+)"', source))
    codes |= {"empty_message", "message_too_long", "history_too_long", "invalid_request"}
    codes |= quota_error_codes()
    return codes - DEFERRED_UNMAPPED


def test_quota_error_codes_are_discovered_statically():
    codes = quota_error_codes()
    assert {DAILY_LIMIT_CODE, "busy", "service_unavailable"} <= codes, codes
    # The account codes are discovered too, so they cannot silently disappear.
    assert {"daily_limit_reached", "not_authenticated"} <= codes
    assert DAILY_LIMIT_CODE in backend_error_codes()


def test_the_account_daily_limit_is_its_own_outcome_on_a_429_only():
    source = js_source()
    assert "daily_limit_reached" in quota_error_codes()
    assert re.search(r"(?<![a-z_])daily_limit_reached: OUTCOME_ACCOUNT_DAILY_LIMIT,", source)
    assert ('if ((code === "anonymous_daily_limit_reached" || code === "daily_limit_reached" ||\n'
            '         code === "account_processing_limit_reached") && status !== 429) {') in source
    assert "if (status === 429) return OUTCOME_BUSY;" in source
    # Neither a number nor a sales prompt: the allowances are the deployment's.
    for copy in (ACCOUNT_DAILY_LIMIT, ACCOUNT_PROCESSING_LIMIT):
        assert not re.search(r"\d", copy.replace("12:00", ""))
        assert not any(word in copy.lower() for word in DAILY_LIMIT_FORBIDDEN)


def test_every_backend_error_code_is_mapped():
    codes = backend_error_codes()
    source = js_source()

    assert {"processing_limit_reached", "service_unavailable", "request_timeout"} <= codes
    assert codes <= set(COPY), codes - set(COPY)

    for code in codes:
        assert re.search(rf"\b{code}:", source), code


def test_every_fixed_message_is_exact():
    source = js_source()

    for message in set(COPY.values()) | {UNREACHABLE, INCOMPLETE, BUSY, STOPPED}:
        assert f'"{message}"' in source, message


def test_no_provider_name_appears_in_the_frontend_script():
    source = APP_JS.read_text(encoding="utf-8").lower()

    for name in ("openai", "tavily", "groq", "cloudflare", "llama", "gpt-"):
        assert name not in source, name


def test_only_the_fetch_rejection_path_uses_network_wording():
    source = js_source()

    assert source.count(UNREACHABLE) == 1
    assert "couldn't reach" not in source.replace(UNREACHABLE, "")
    # The outcome carrying it is defined once and used twice, each for a rejected fetch: a chat
    # message's and a Space message's.
    assert source.count("OUTCOME_UNREACHABLE") == 3
    rejection = source[source.index("No HTTP response was received"):]
    rejection = rejection[: rejection.index("})")]
    assert "OUTCOME_UNREACHABLE" in rejection
    space = source[source.index("function requestSpaceReply"):]
    space = space[space.index("// Stopping does not stop the server"):]
    space = space[: space.index("})")]
    assert "OUTCOME_UNREACHABLE" in space


def test_later_stage_failures_use_completion_wording():
    source = js_source()

    assert f'"{INCOMPLETE}"' in source
    assert source.count("OUTCOME_INCOMPLETE") >= 5


def test_app_js_cache_key():
    page = INDEX_HTML.read_text(encoding="utf-8")

    assert re.findall(r'src="app\.js\?v=([^"]+)"', page) == [CACHE_KEY]
    assert re.findall(r'href="app\.css\?v=([^"]+)"', page) == [CSS_CACHE_KEY]
    assert page.count("?v=0.18.4") == 3


def test_no_public_url_or_cdn_dependency():
    for path in (APP_JS, INDEX_HTML):
        assert not re.search(r"https?://", path.read_text(encoding="utf-8")), path


def test_production_and_storage_boundaries():
    source = APP_JS.read_text(encoding="utf-8")

    # The homepage handoff is the one sessionStorage use (test_homepage_handoff.py):
    # it may read, remove and mark, and never touches cookies or localStorage.
    handoff = source[source.index("  /* ---- the homepage's one-time handoff"):
                     source.index("  var handoff = takeHandoff();")]
    assert not re.search(r"document\.cookie|\blocalStorage\s*[.\[]|sendBeacon|\bconsole\.", handoff)
    rest = source.replace(handoff, "")
    # API use, not the words (the header comment says none of these are used).
    for forbidden in (r"\blocalStorage\s*[.\[]", r"\bsessionStorage\s*[.\[]",
                      r"\bindexedDB\s*\.", r"document\.cookie", r"\bconsole\.",
                      r"location\.reload", r"sendBeacon", r"__HARNESS"):
        assert not re.search(forbidden, rest), forbidden


def test_only_app_js_app_css_and_index_html_changed_in_the_frontend():
    """Relative to the imported baseline, the frontend source changed only in
    app.js, app.css and index.html (vendored assets are untouched)."""
    git = shutil.which("git")
    assert git, "git is required for this check"

    changed = subprocess.run(
        [git, "diff", "--name-only", BASELINE_COMMIT, "--", "frontend"],
        cwd=REPO, capture_output=True, text=True, check=True,
    ).stdout.split()
    untracked = subprocess.run(
        [git, "ls-files", "--others", "--exclude-standard", "--", "frontend"],
        cwd=REPO, capture_output=True, text=True, check=True,
    ).stdout.split()

    # Plus exactly the two vendored highlight.js files (pinned by hash below), and (Phase 4C.1) the appearance
    # script, whose every permitted action test_homepage_handoff.py checks.
    assert set(changed) | set(untracked) <= {
        "frontend/app.js", "frontend/app.css", "frontend/index.html", "frontend/appearance.js",
    } | VENDORED_HIGHLIGHT


# --- files ---------------------------------------------------------------------------------------


def test_files_in_a_reply_are_download_links_and_malformed_entries_are_dropped(browser_results):
    result = scenario(browser_results, "files_in_reply")
    chips = step(result, "reply")["chips"]
    assert [chip["href"] for chip in chips] == ["/api/files/AbCdEfGhIjKlMnOpQrStUv", "/api/files/AAAAAAAAAAAAAAAAAAAAAA"]
    first, hostile = chips
    assert (first["name"], first["download"], first["meta"]) == ("launch-plan.pptx", "launch-plan.pptx",
                                                                 "PowerPoint · 228 KB")
    assert hostile["name"] == "<img src=x onerror=alert(1)>.pdf" and hostile["html"] is False   # Text, never HTML.
    assert step(result, "reply")["attachShown"] is False                 # Not a files deployment.
    assert [r["url"] for r in result["requests"]] == ["/api/chat"]


def test_a_files_deployment_offers_attachments_to_an_account_with_access(browser_results):
    result = scenario(browser_results, "files_offered")
    assert step(result, "offered")["attachShown"] is True
    attached = step(result, "attached")
    assert attached["attachments"] == ["budget.xlsx"] and attached["attachmentsShown"] is True
    probe, upload, chat = result["requests"]
    assert (probe["url"], probe["method"]) == ("/api/files", "GET")
    assert (upload["url"], upload["method"], upload["contentType"]) == ("/api/files", "POST", "application/octet-stream")
    assert chat["url"] == "/api/chat" and chat["body"]["file_ids"] == ["CcCcCcCcCcCcCcCcCcCcCc"]
    sent = step(result, "sent")
    assert sent["attachments"] == [] and sent["attachmentsShown"] is False   # Cleared once the reply is shown.
    assert [chip["name"] for chip in sent["chips"]] == ["launch-plan.pptx"]



def test_a_ready_file_shows_its_card_and_next_step_and_summarize_is_one_explicit_request(browser_results):
    result = scenario(browser_results, "files_summarize")
    ready = step(result, "ready")
    assert ready["cards"] == [{"name": "Q3 report.pdf", "state": "PDF · Ready", "icon": True,
                               "remove": "Remove Q3 report.pdf"}]
    assert ready["hint"] == ["Ask Kalillac what to do with this file, or", "Summarize file"]
    # Focus is back in the composer, and choosing the file sent nothing to the chat.
    assert ready["focused"] == "composer-input" and ready["requestCount"] == 2
    assert [r["url"] for r in result["requests"][:2]] == ["/api/files", "/api/files"]
    chat = result["requests"][2]
    assert chat["url"] == "/api/chat" and chat["body"]["message"] == "Summarize the attached file."
    assert chat["body"]["file_ids"] == ["CcCcCcCcCcCcCcCcCcCcCc"]
    summarized = step(result, "summarized")
    assert summarized["draft"] == "my unsent draft" and summarized["cards"] == [] and summarized["hint"] is None

def test_an_attached_image_is_previewed_from_the_stored_copy_and_sent(browser_results):
    result = scenario(browser_results, "images_attach_send")
    offered = step(result, "offered")
    assert offered["attachShown"] is True and offered["accept"].endswith(",.png,.jpg,.jpeg,.webp,.gif")
    attached = step(result, "attached")
    assert attached["attachments"] == ["receipt.jpg"] and attached["thumbs"] == [{"blob": True, "alt": ""}]
    probe, upload, preview, chat = result["requests"]
    assert (upload["url"], upload["method"]) == ("/api/files", "POST")
    assert (preview["url"], preview["method"]) == ("/api/files/DdDdDdDdDdDdDdDdDdDdDd", "GET")
    assert chat["body"]["file_ids"] == ["DdDdDdDdDdDdDdDdDdDdDd"]
    assert step(result, "sent")["attachments"] == [] and step(result, "sent")["thumbs"] == []


def test_a_refused_image_shows_one_fixed_line_and_attaches_nothing(browser_results):
    result = scenario(browser_results, "images_refused")
    refused = step(result, "refused")
    assert refused["status"] == "Animated images can’t be attached. Try a still image."
    assert refused["attachments"] == [] and refused["attachmentsShown"] is False
    assert step(result, "unknown-code")["status"] == "Kalillac couldn’t attach that file. Please try again."
    accepted = step(result, "accepted")
    assert accepted["status"] is None and accepted["attachments"] == ["notes.txt"] and accepted["thumbs"] == []
    page = step(result, "refused-page")["threadText"]
    assert not any(sentinel in page for sentinel in SENTINELS)


def test_a_held_back_edit_is_confirmed_with_one_fixed_message_and_its_single_use_id(browser_results):
    result = scenario(browser_results, "files_edit_confirm")
    offered = step(result, "offered")
    assert offered["buttons"] == 1                                  # The malformed id is not offered.
    assert offered["text"].startswith("This edit was held back because a total would no longer add up.")
    probe, first, confirmed = result["requests"]
    assert "file_confirmations" not in first["body"]
    assert confirmed["body"]["message"] == "Apply that edit exactly as I asked."
    assert confirmed["body"]["file_confirmations"] == ["conf_1-x"]
    assert confirmed["body"]["file_ids"] == ["CcCcCcCcCcCcCcCcCcCcCc"]
    after = step(result, "confirmed")
    assert after["draft"] == "my unsent draft" and after["disabled"] == [True]   # Pressed twice: sent once.
    page = step(result, "confirmed-page")["threadText"]
    assert "Apply that edit exactly as I asked." in page and "Applied." in page and "<b>" not in page


def test_without_the_images_mark_the_chooser_offers_no_image_type(browser_results):
    assert ".png" not in step(scenario(browser_results, "files_offered"), "offered")["accept"]


def test_a_files_deployment_shows_an_account_without_access_why_and_uploads_nothing(browser_results):
    result = scenario(browser_results, "files_offered_no_access")
    # The + is shown, so the customer can find out that files are part of Premium; nothing is uploaded.
    assert step(result, "not-offered")["attachShown"] is True
    assert [(r["url"], r["method"]) for r in result["requests"]] == [("/api/files", "GET")]


MENU_ITEMS = [
    ["Upload files", "PDF, Word, Excel, PowerPoint or text · up to 10 MB"],
    ["Document", "Word (.docx): reports, letters, guides"],
    ["Spreadsheet", "Excel (.xlsx): tables, budgets, formulas"],
    ["Presentation", "PowerPoint (.pptx) slides"],
    ["PDF", "A print-ready document (.pdf)"],
    ["Markdown", "Formatted plain text (.md)"],
    ["CSV", "Data for any spreadsheet app (.csv)"],
]


def test_a_premium_account_finds_the_file_menu_and_a_chosen_format_goes_with_the_next_message(browser_results):
    result = scenario(browser_results, "files_offered_menu")
    closed = step(result, "closed")
    assert closed["plusShown"] and closed["access"] == "ready" and closed["expanded"] == "false"
    assert closed["plusLabel"] == "Files: upload or create" and closed["menuOpen"] is False
    opened = step(result, "open")
    assert opened["menuOpen"] and opened["expanded"] == "true" and opened["note"] is None
    assert [item[:2] for item in opened["items"]] == MENU_ITEMS
    assert all(item[2] is False and item[3] is True for item in opened["items"])     # Open, each with its icon.
    assert opened["focused"] == "upload"                                              # Focus moves into the menu.
    assert step(result, "arrow-down")["focused"] == "docx"
    escaped = step(result, "escaped")
    assert escaped["menuOpen"] is False and escaped["focused"] == "attach-btn"        # Escape returns to the +.
    chosen = step(result, "chosen")
    assert chosen["menuOpen"] is False and chosen["chip"] == "Word document" and chosen["focused"] == "composer-input"
    assert chosen["placeholder"] == "Describe the Word document you want…"
    assert chosen["requestCount"] == 1                                                # Choosing sends nothing.
    probe, made, plain = result["requests"]
    assert (probe["url"], probe["method"]) == ("/api/files", "GET")
    assert made["url"] == "/api/chat" and made["body"]["file_format"] == "docx"
    assert made["body"]["message"] == "A short guide to caring for houseplants" and "file_ids" not in made["body"]
    sent = step(result, "sent")
    assert sent["chip"] is None and sent["placeholder"] == "Message Kalillac AI…"      # Used once, then cleared.
    assert sent["formats"] == ["Create a Word document"]
    assert "file_format" not in plain["body"]                                          # The next message is ordinary.
    assert step(result, "upload") == {"label": "upload", "chooser": 1, "menuOpen": False}


def test_a_free_account_sees_that_files_are_premium_and_cannot_choose_or_upload(browser_results):
    result = scenario(browser_results, "files_offered_menu_free")
    opened = step(result, "open")
    assert opened["plusShown"] and opened["access"] == "premium" and opened["menuOpen"]
    assert opened["note"] == "Create documents and upload files with Kalillac Premium."
    assert opened["noteLinks"] == [["See what Premium includes", "/account/premium", "_blank"]]
    assert all(item[2] is True for item in opened["items"])                            # Every action is closed.
    assert opened["focused"] == "See what Premium includes"
    locked = step(result, "locked-click")
    assert locked["chooser"] == 0 and locked["chip"] is None and locked["menuOpen"]
    noticed = step(result, "noticed")
    # The server's fixed code becomes fixed copy under that answer; an unknown code shows nothing.
    assert noticed["notices"] == [["files_require_premium",
                                   "Downloadable files, like Word, Excel, PowerPoint and PDF, are part of Kalillac "
                                   "Premium. See what Premium includes",
                                   [["See what Premium includes", "/account/premium", "_blank"]]]]
    assert [(r["url"], r["method"]) for r in result["requests"]] == [("/api/files", "GET"), ("/api/chat", "POST"),
                                                                    ("/api/chat", "POST")]
    assert all("file_format" not in r["body"] for r in result["requests"][1:])


def test_without_an_account_the_menu_and_notice_lead_to_sign_in_and_premium(browser_results):
    result = scenario(browser_results, "files_offered_menu_signed_out")
    opened = step(result, "open")
    assert opened["plusShown"] and opened["access"] == "sign-in"
    assert opened["note"] == "Create documents and upload files with a Kalillac Premium account."
    assert opened["noteLinks"] == [["Sign in", "/account/sign-in?next=%2Fapp%2F", "_blank"],
                                   ["About Premium", "/account/premium", "_blank"]]
    assert all(item[2] is True for item in opened["items"])
    assert step(result, "noticed")["notices"] == [[
        "files_require_sign_in",
        "Downloadable files, like Word, Excel, PowerPoint and PDF, come with a Kalillac Premium account. "
        "Sign in · About Premium",
        [["Sign in", "/account/sign-in?next=%2Fapp%2F", "_blank"], ["About Premium", "/account/premium", "_blank"]]]]


# --- reasoning modes -----------------------------------------------------------------------------


def test_without_the_deployment_mark_no_mode_is_offered_or_sent(browser_results):
    result = scenario(browser_results, "success")
    assert all("reasoning_mode" not in (body or {}) for body in bodies(result))


def test_reasoning_modes_are_chosen_with_the_mouse_and_keyboard_and_sent(browser_results):
    result = scenario(browser_results, "reasoning_offered")
    start = step(result, "start")
    assert start["pickerShown"] is True and start["checked"] == ["balanced"]
    # Premium with Deep enabled (the server lists it for this account): nothing is unavailable, so there is no
    # note, no Learn more and no lock anywhere.
    for label in ("start", "deep-clicked", "arrow-right", "arrow-left"):
        snap = step(result, label)
        assert (snap["unavailable"], snap["titles"], snap["note"], snap["quietNote"], snap["learn"]) == \
            ([], [], None, None, None), label
    assert step(result, "deep-clicked")["checked"] == ["deep"]
    right = step(result, "arrow-right")
    assert right["checked"] == ["quick"] and right["focused"] == "quick"
    assert step(result, "arrow-left")["checked"] == ["deep"]
    first, second = bodies(result)
    assert first["reasoning_mode"] == "balanced" and second["reasoning_mode"] == "deep"
    # Every mode has its icon and visible label; the one question about modes was asked once, outside the chat.
    assert start["labels"] == [["Quick", True], ["Balanced", True], ["Deep", True]] and start["unavailable"] == []
    assert result["modeRequests"] == [{"url": "/api/chat/reasoning-modes", "method": "GET"}]


def test_a_free_account_sees_deep_as_premium_and_can_never_select_or_send_it(browser_results):
    result = scenario(browser_results, "reasoning_free_account")
    start = step(result, "start")
    assert start["unavailable"] == ["deep"] and start["checked"] == ["balanced"] and start["note"] is None
    # Free, with Deep available through Premium (the server says so): the lock and the Premium wording.
    assert start["titles"] == [["deep", "Deep reasoning is part of Kalillac Premium", 1,
                                ", available with Kalillac Premium"]]
    clicked = step(result, "deep-clicked")
    assert clicked["checked"] == ["balanced"]
    assert clicked["note"] == "Deep reasoning is part of Kalillac Premium. Your message will use Balanced. Learn more"
    assert clicked["learn"] == ["BUTTON", "button", "Learn more", "dialog"]
    assert step(result, "arrow-right")["checked"] == ["quick"] and step(result, "arrow-right")["focused"] == "quick"
    assert step(result, "arrow-left")["checked"] == ["balanced"]
    (body,) = bodies(result)
    assert body["reasoning_mode"] == "balanced"


# Availability the server has not confirmed: nothing selected, nothing selectable, nothing sent, no Premium.
UNKNOWN = "Reasoning options couldn’t be loaded. Your message will use Kalillac’s default reasoning."
PENDING = "Reasoning options are still loading. Your message will use Kalillac’s default reasoning."
HELD = {"checked": [], "unavailable": ["quick", "balanced", "deep"], "busy": "true", "locks": 0, "note": None,
        "quietNote": None, "learn": None}


def held(snap):
    return {key: snap[key] for key in HELD}


@pytest.mark.parametrize("name", ["reasoning_modes_failed", "reasoning_modes_malformed"])
def test_without_the_servers_answer_no_mode_is_selected_selectable_or_sent(browser_results, name):
    result = scenario(browser_results, name)
    for label in ("start", "deep-clicked", "arrow-right", "after-retries"):
        snap = step(result, label)
        assert held(snap) == HELD, label                          # The page's own "Balanced" is not shown.
        assert snap["status"] == [UNKNOWN, "status"], label        # Said beside the picker; no word of Premium.
        assert all(title == [mode, "", 0, None] for title, mode in zip(snap["titles"], ("quick", "balanced", "deep")))
    (body,) = bodies(result)
    assert "reasoning_mode" not in body                            # The server's default runs: every plan has it.
    # Asked on load and three more times, then not again.
    assert len(result["modeRequests"]) == 4 and step(result, "after-retries")["modeRequests"] == 4


def test_a_passing_failure_recovers_and_only_the_answer_enables_a_mode(browser_results):
    result = scenario(browser_results, "reasoning_modes_recovers")
    for label in ("failed", "failed-again"):
        assert held(step(result, label)) == HELD and step(result, label)["status"] == [UNKNOWN, "status"], label
    recovered = step(result, "recovered")
    assert recovered["checked"] == ["balanced"] and recovered["unavailable"] == ["deep"] and recovered["locks"] == 1
    assert recovered["status"] is None and recovered["busy"] is None
    first, second = bodies(result)
    assert "reasoning_mode" not in first and second["reasoning_mode"] == "balanced"
    assert step(result, "settled")["modeRequests"] == 3 == len(result["modeRequests"])


def test_until_a_late_answer_arrives_nothing_is_selected_or_sent(browser_results):
    result = scenario(browser_results, "reasoning_modes_delayed")
    pending = step(result, "pending")
    assert held(pending) == HELD and pending["status"] is None      # A late answer is not yet a failure.
    clicked = step(result, "pending-clicked")
    assert held(clicked) == HELD and clicked["status"] == [PENDING, "status"]
    answered = step(result, "answered")
    assert answered["checked"] == ["balanced"] and answered["unavailable"] == ["deep"] and answered["status"] is None
    first, second = bodies(result)
    assert "reasoning_mode" not in first and second["reasoning_mode"] == "balanced"


def test_the_servers_default_is_the_mode_selected_and_sent(browser_results):
    result = scenario(browser_results, "reasoning_server_default")
    assert step(result, "start")["checked"] == ["quick"]
    (body,) = bodies(result)
    assert body["reasoning_mode"] == "quick"


def test_an_anonymous_visitor_sees_deep_locked_and_never_sends_it(browser_results):
    result = scenario(browser_results, "reasoning_anonymous")
    start = step(result, "start")
    assert start["checked"] == ["balanced"] and start["unavailable"] == ["deep"] and start["locks"] == 1
    assert step(result, "deep-clicked")["checked"] == ["balanced"]
    assert step(result, "keys")["checked"] == ["balanced"]          # The keys skip Deep both ways.
    (body,) = bodies(result)
    assert body["reasoning_mode"] == "balanced"
    assert "response_length" not in body                          # A visitor has no account preferences.


# --- Phase 4C.3: the account's preferences in the chat ----------------------------------------------------------

def test_the_account_default_mode_and_response_length_go_with_its_messages(browser_results):
    result = scenario(browser_results, "reasoning_preferences_concise")
    assert step(result, "start")["checked"] == ["quick"]           # The account's default, which the plan includes.
    first, second = bodies(result)
    assert (first["reasoning_mode"], first["response_length"]) == ("quick", "concise")
    # Another mode chosen in the picker applies to the next message of this conversation; the length stays.
    assert (second["reasoning_mode"], second["response_length"]) == ("balanced", "concise")
    assert step(result, "after")["checked"] == ["balanced"]
    assert len(result["modeRequests"]) == 1 and len(result["meRequests"]) == 1     # Nothing more was asked.


def test_standard_sends_exactly_what_it_sent_before(browser_results):
    result = scenario(browser_results, "reasoning_preferences_standard")
    assert step(result, "start")["checked"] == ["balanced"]
    (body,) = bodies(result)
    assert "response_length" not in body and body["reasoning_mode"] == "balanced"


def test_a_saved_mode_the_plan_no_longer_includes_is_never_used_and_the_note_says_why(browser_results):
    result = scenario(browser_results, "reasoning_preferences_lapsed")
    start = step(result, "start")
    assert start["checked"] == ["balanced"] and start["unavailable"] == ["deep"]
    assert start["note"].startswith("Deep reasoning is part of Kalillac Premium. Your message will use Balanced.")
    (body,) = bodies(result)
    assert body["reasoning_mode"] == "balanced" and body["response_length"] == "detailed"


# --- Phase 4C.3 acceptance correction (PREF-CONVERSATION-01): new conversations and the account's default ----------

def chat_modes(result):
    return [r["body"].get("reasoning_mode") for r in result["requests"] if r["url"] == "/api/chat"]


def checked(result, label):
    return step(result, label)["checked"]


def test_a_new_conversation_starts_with_the_saved_default_not_the_last_choice(browser_results):
    """The independent reproduction: Quick saved, Balanced chosen, New conversation, then a fresh message."""
    result = scenario(browser_results, "reasoning_preferences_new_conversation")
    assert checked(result, "start") == ["quick"] and checked(result, "explicit") == ["balanced"]
    assert checked(result, "new-conversation") == ["quick"]
    # A mode chosen in the new conversation applies to its following messages.
    assert checked(result, "explicit-in-new") == ["balanced"] and checked(result, "after") == ["balanced"]
    assert chat_modes(result) == ["quick", "balanced", "quick", "balanced"]
    fresh = [r["body"] for r in result["requests"] if r["url"] == "/api/chat"][2]
    assert fresh.get("history") in (None, []) and fresh.get("session_id") is None    # Genuinely new.
    assert len(result["modeRequests"]) == 1                    # The page's modes are not asked again.


def test_end_and_erase_starts_the_next_conversation_with_the_default(browser_results):
    result = scenario(browser_results, "reasoning_preferences_erase")
    assert checked(result, "erased") == ["quick"]
    assert chat_modes(result) == ["quick", "balanced", "quick"]


def test_a_late_account_answer_never_overrides_a_mode_chosen_since(browser_results):
    result = scenario(browser_results, "reasoning_preferences_delayed_choice")
    assert checked(result, "new-conversation") == ["quick"] and checked(result, "chosen") == ["balanced"]
    assert checked(result, "settled") == ["balanced"]
    assert chat_modes(result)[-1] == "balanced"
    assert len(result["meRequests"]) == 2                      # New conversation asked the account once more.


def test_a_new_conversation_with_no_choice_yet_follows_the_accounts_latest_default(browser_results):
    result = scenario(browser_results, "reasoning_preferences_changed_default")
    assert checked(result, "new-conversation") == ["quick"]
    assert checked(result, "settled") == ["balanced"]           # Saved elsewhere, confirmed by the current answer.
    assert chat_modes(result)[-1] == "balanced"


def test_a_message_in_flight_and_its_conversation_keep_their_mode(browser_results):
    result = scenario(browser_results, "reasoning_preferences_begun")
    assert checked(result, "new-conversation") == ["quick"]
    assert checked(result, "in-flight") == ["quick"] and checked(result, "answered") == ["quick"]
    assert chat_modes(result) == ["quick", "balanced", "quick", "quick"]


def test_a_saved_mode_the_plan_no_longer_includes_falls_back_in_a_new_conversation(browser_results):
    result = scenario(browser_results, "reasoning_preferences_lapsed_new")
    assert checked(result, "start") == ["balanced"] and checked(result, "explicit") == ["quick"]
    new = step(result, "new-conversation")
    assert new["checked"] == ["balanced"] and new["unavailable"] == ["deep"]
    assert new["note"].startswith("Deep reasoning is part of Kalillac Premium. Your message will use Balanced.")
    assert chat_modes(result) == ["quick", "balanced"]
    assert "deep" not in chat_modes(result)


def test_a_premium_accounts_saved_deep_returns_in_a_new_conversation(browser_results):
    result = scenario(browser_results, "reasoning_preferences_premium_new")
    assert checked(result, "start") == ["deep"] and step(result, "start")["unavailable"] == []
    assert checked(result, "new-conversation") == ["deep"]
    assert chat_modes(result) == ["quick", "deep"]


def test_with_no_saved_default_and_for_a_visitor_the_selection_stays_as_before(browser_results):
    for name in ("reasoning_preferences_none_new", "reasoning_preferences_anonymous"):
        result = scenario(browser_results, name)
        assert checked(result, "start") == ["balanced"], name
        assert checked(result, "new-conversation") == ["quick"], name
        assert chat_modes(result) == ["quick", "quick"], name
    visitor = scenario(browser_results, "reasoning_preferences_anonymous")
    assert all("response_length" not in r["body"] for r in visitor["requests"] if r["url"] == "/api/chat")


def test_another_accounts_answer_never_brings_its_default(browser_results):
    result = scenario(browser_results, "reasoning_preferences_switched")
    assert checked(result, "start") == ["balanced"]
    # New conversation started with this account's Balanced; the other account's Quick is never applied.
    assert checked(result, "after-switch") == ["balanced"]
    assert result["replacements"] == ["/app/"]
    assert chat_modes(result) == ["quick"]


def test_spaces_new_conversations_start_with_the_default_and_opened_ones_keep_the_selection(browser_results):
    result = scenario(browser_results, "reasoning_preferences_space")
    assert checked(result, "start") == ["quick"]
    assert checked(result, "reopened") == ["balanced"]                  # An existing conversation: as before.
    assert checked(result, "new-space-conversation") == ["quick"]       # The Space bar's New conversation.
    assert checked(result, "explicit-in-space") == ["balanced"]
    assert checked(result, "left") == ["quick"]                         # Leaving: a new temporary conversation.
    posts = [(url, body) for method, url, body in spaces_requests(result) if method == "POST"]
    space_sends = [body for url, body in posts if url.endswith("/messages")]
    assert [b["reasoning_mode"] for b in space_sends] == ["quick"]
    assert [url for url, body in posts if url.endswith("/messages")] == [
        "/api/spaces/11111111-1111-4111-8111-111111111111/conversations/44444444-4444-4444-8444-444444444444/messages"]
    assert chat_modes(result) == ["quick"]


def test_the_spaces_lists_new_conversation_begins_with_the_default_beside_an_empty_one_or_not(browser_results):
    for name in ("reasoning_preferences_space_start_beside_empty", "reasoning_preferences_space_start_create"):
        result = scenario(browser_results, name)
        assert checked(result, "explicit") == ["balanced"], name
        assert checked(result, "started") == ["quick"], name


def test_a_signed_in_account_gets_its_menu_and_plan_without_spaces(browser_results):
    result = scenario(browser_results, "accounts_signed_in_menu")
    before = step(result, "before")
    assert before["plan"] == "Adults 18+" and before["links"] == [{"href": "/account", "text": "Account", "target": None}]
    established = step(result, "established")
    assert established["plan"] == "Free · adults 18+"
    assert established["links"] == [{"href": None, "text": "Account", "target": None}]          # The menu's button.
    assert result["planRequests"] == [{"url": "/api/account/entitlements", "method": "GET"}]
    assert len(result["meRequests"]) == 1 and established["requestCount"] == 0      # No Spaces question, nothing else.


# --- the refinement pass: save status, Spaces search and layout, more conversations, Learn more ---------------

SAVED = ["saved", "Saved to your account", "status", True]
NOT_SAVED = ["unsaved", "Last message not saved", "status", True]
NOT_CONFIRMED = ["unknown", "Save not confirmed", "status", True]


def test_the_save_status_only_ever_says_what_the_server_confirmed(browser_results):
    result = scenario(browser_results, "spaces_save_status")
    save = {s_["label"]: s_["save"] for s_ in result["steps"] if "save" in s_}
    assert save["opened"] == SAVED                                  # The messages the server returned.
    assert save["generating"] == ["working", "Generating…", "status", True]      # Not "saved" while in flight.
    assert save["saved"] == SAVED                                   # A 200 carrying both stored rows.
    # A refusal the server names stores nothing: it never reads as saved.
    assert save["refused"] == NOT_SAVED and save["provider-failed"] == NOT_SAVED
    # What the page cannot know is not claimed either way: a stopped or lost request, a 404 (which a failed
    # save can also be), and a 200 that does not carry the stored rows.
    assert [save[k] for k in ("stopped", "lost", "not-found", "no-rows")] == [NOT_CONFIRMED] * 4
    assert save["retried"] == SAVED                                 # Retry (the same key) settles it.
    assert save["new-empty"] == ["auto", "Saves automatically", "status", True]
    assert save["left"][0] == "auto"
    # No Save button anywhere, and the failure copy never shows server text.
    index = INDEX_HTML.read_text(encoding="utf-8")
    assert ">Save<" not in index and "RAW-SECRET" not in str(step(result, "provider-failed-page"))
    # Every retry of a message reuses its key; nothing was re-sent under a new one.
    keys = [b["client_request_id"] for m, u, b in spaces_requests(result) if m == "POST" and u.endswith("/messages")]
    assert keys[2] == keys[3] and keys[4] == keys[5] == keys[6] and len(set(keys)) == 5


def test_the_save_status_is_set_from_server_answers_only():
    """Statically: "saved" is written in exactly two places, each behind what the server returned."""
    source = APP_JS.read_text(encoding="utf-8")
    assert source.count('setSaveState(TURNS.length ? "saved" : "auto")') == 1      # Rows the server returned.
    assert source.count('if (exchangeStored(data) && failedExchange !== exchange) {') == 1
    assert source.count('setSaveState("saved")') == 1
    assert len(re.findall(r'setSaveState\(.*"saved"', source)) == 2
    # Nothing about a Space or a saved conversation is kept in the browser: the Spaces code touches no storage.
    spaces = source[source.index("// ---- Spaces (saved conversations)"):source.index("// ---- End & erase")]
    assert "setSaveState" in spaces and "renderSpaces" in spaces
    for forbidden in ("localStorage", "sessionStorage", "indexedDB", "document.cookie"):
        assert forbidden not in spaces, forbidden


def test_space_search_covers_every_space_and_filters_on_the_page(browser_results):
    result = scenario(browser_results, "spaces_search_1280x800")
    listed = step(result, "listed")
    # Both pages were read (the server's cursor followed), so the search covers every Space of the account.
    assert spaces_requests(result)[1:3] == [("GET", "/api/spaces?limit=50", None),
                                            ("GET", "/api/spaces?limit=50&cursor=cursor-PAGE_2", None)]
    assert listed["searchShown"] and listed["placeholder"] == "Search Spaces…" and listed["labelled"]
    assert len(listed["items"]) == 8 and listed["items"][-1] == "<b>Markup</b>"       # A name is text.
    typed = step(result, "typed")
    assert typed["items"] == ["Research", "research notes", "Older research"]          # Case-insensitive.
    assert step(result, "trimmed")["items"] == ["Work stuff", "<b>Markup</b>"]
    none = step(result, "no-match")
    assert none["items"] == [] and none["tone"] is None
    assert none["status"] == "No Spaces match “zebra”. Clear the search to see all your Spaces."
    # Escape clears the search first (and does not close the dialog); clearing restores the whole list.
    cleared = step(result, "escape-clears")
    assert cleared["value"] == "" and len(cleared["items"]) == 8 and cleared["dialogOpen"] and cleared["status"] == ""
    assert step(result, "escape-default")["prevented"] is True
    # While searching, the dialog keeps its height (the field does not move as the list narrows); the hold
    # ends with the search.
    assert typed["height"] == none["height"] == listed["height"] == cleared["height"] and listed["height"] > 300
    assert step(result, "few")["height"] < listed["height"]
    # Typing made no request at all.
    assert {step(result, k)["requestCount"] for k in ("listed", "typed", "trimmed", "no-match", "escape-clears",
                                                      "arrow-down", "arrow-up")} == {3}
    # The keyboard: Down into the list, Up back to the field, Enter opens the first match.
    assert step(result, "arrow-down")["focused"] == "Calculus3 conversations"
    assert step(result, "arrow-up")["focused"] == "spaces-search-input"
    opened = step(result, "enter-opens")
    assert opened["title"] == "Calculus" and not opened["searchShown"] and opened["focused"] == "spaces-dialog-title"
    back = step(result, "back")
    assert back["searchShown"] and back["value"] == "calc" and back["items"] == ["Calculus"]
    # A new opening lists everything again; with only a few Spaces there is no search, and the introduction stays.
    few = step(result, "few")
    assert not few["searchShown"] and few["value"] == "" and len(few["items"]) == 4 and few["hintShown"]


@pytest.mark.parametrize("name,phone", [("spaces_long_list_360x640", True), ("spaces_long_list_1280x800", False)])
def test_a_long_list_scrolls_inside_the_dialog_and_keeps_its_actions_in_view(browser_results, name, phone):
    result = scenario(browser_results, name)
    for label in ("listed", "arrow-down", "end", "up-to-search", "space"):
        snap = step(result, label)
        assert snap["viewport"] == ([360, 640] if phone else [1280, 800]), label
        assert snap["items"] == (40 if label == "space" else 30), label
        # The dialog fits the window; only the list between its head and foot scrolls (no nested scrolling).
        assert snap["dialogInView"] and not snap["dialogScrolls"] and snap["bodyScrolls"], label
        assert snap["scrollers"] == ["spaces-dialog-body"], (label, snap["scrollers"])
        assert snap["titleInView"] and snap["newInView"] and snap["closeInView"], label
        assert snap["overflow"] <= 0 and snap["bodyOverflowX"] <= 0, label
        if label != "space":
            assert snap["searchInView"], label
        if phone:
            assert snap["small"] == [], (label, snap["small"])                    # 44 px targets.
    assert step(result, "arrow-down")["focused"] == "Recipes"
    assert step(result, "end")["focused"] == "Space 30"
    assert step(result, "up-to-search")["focused"] == "spaces-search-input"
    parts = step(result, "space-parts")
    # Phase 5: the Space page's two tabs and options menu; the optional title and New conversation in view above the list.
    assert parts["tabs"] == ["Conversations (selected)", "Instructions"] and parts["menu"]
    assert parts["dialogInView"] and parts["closeInView"] and parts["newShown"]


def test_a_space_with_more_conversations_than_a_page_offers_the_rest(browser_results):
    result = scenario(browser_results, "spaces_more_conversations")
    first = step(result, "first-page")
    assert first["items"] == ["Plan2 messages", "Notes4 messages"] and first["more"] == ["Show more conversations"]
    second = step(result, "second-page")
    # The next page is read with the server's own cursor; a conversation is never listed twice; then no more.
    assert spaces_requests(result)[-1] == (
        "GET", f"/api/spaces/{SPACE_A}/conversations?limit=50&cursor=cursor-NEXT_1", None)
    assert second["items"] == ["Plan2 messages", "Notes4 messages", "Oldest6 messages"] and second["more"] == []
    assert second["focused"] == "Oldest6 messages"                  # Focus follows to what was added.


MODE_COPY = [
    "Prioritizes speed for straightforward questions and everyday tasks.",
    "Provides a practical balance between response speed and reasoning effort.",
    "Uses additional reasoning effort for demanding tasks involving multiple steps, complex programming, "
    "mathematical reasoning, and detailed analysis.",
]


@pytest.mark.parametrize("name", ["reasoning_learn_more", "reasoning_learn_more_accounts",
                                  "reasoning_learn_more_360x640"])
def test_learn_more_explains_the_modes_without_changing_anything(browser_results, name):
    result = scenario(browser_results, name)
    assert step(result, "deep-clicked")["learn"] == ["BUTTON", "button", "Learn more", "dialog"]
    before, opened = step(result, "before"), step(result, "opened")
    assert not before["open"]
    assert opened["open"] and opened["modal"] is True and opened["labelledBy"] == "modes-dialog-title"
    assert opened["title"] == "Understanding reasoning modes"
    assert opened["terms"] == ["Quick", "Balanced", "Deep Premium"] and opened["descriptions"] == MODE_COPY
    # The server said Deep is what Premium adds: only Deep is marked, and only as Premium.
    assert opened["tags"] == [["quick", None, False], ["balanced", None, False], ["deep", "Premium", False]]
    assert opened["note"] == ("Deep reasoning is available with Kalillac Premium. Choosing a mode never changes "
                              "your plan: your message always uses the mode shown as selected.")
    assert opened["focused"] == "modes-close" and opened["inView"] and opened["overflow"] <= 0
    assert opened["small"] == []                                    # Close and the link are 44 px targets.
    # The way to the plan is offered only where there are accounts, and in a new tab (the chat stays).
    expected = (["Explore Kalillac Premium", "/account/premium", "_blank", "noopener"]
                if name == "reasoning_learn_more_accounts" else None)
    assert opened["explore"] == expected
    # Escape and Close both close it, and focus returns to Learn more.
    for label in ("escaped", "closed"):
        closed = step(result, label)
        assert not closed["open"] and closed["focused"] == "mode-learn", label
    # Reading about the modes asked the server nothing and chose nothing: Balanced stays, and is what is sent.
    assert {step(result, k)["requestCount"] for k in ("before", "opened", "escaped", "closed")} == {0}
    assert all(step(result, k)["checked"] == ["balanced"] for k in ("opened", "escaped", "closed"))
    (body,) = bodies(result)
    assert body["reasoning_mode"] == "balanced"


def test_the_reasoning_dialog_promises_no_result():
    index = INDEX_HTML.read_text(encoding="utf-8")
    start = index.index('<dialog class="modes-dialog"')
    lower = index[start:index.index("</dialog>", start)].lower()
    for word in ("better", "best", "smarter", "accura", "guarantee", "always right", "%", "benchmark",
                 "upgrade now", "$", "unlimited"):
        assert word not in lower, word


# --- review corrections (independent review of 441dd12) -------------------------------------------------------------

def test_an_ambiguous_answer_is_never_reported_as_not_saved(browser_results):
    result = scenario(browser_results, "spaces_save_ambiguous")
    save = {s_["label"]: s_["save"] for s_ in result["steps"] if "save" in s_}
    # A database failure during the save: the exchange may be durably stored (the backend test
    # test_a_lost_commit_acknowledgement_... stores it and gets this very answer). Never "not saved".
    assert save["commit-acknowledgement-lost"] == NOT_CONFIRMED
    lost = step(result, "commit-acknowledgement-lost-page")
    assert lost["assistants"][-1]["actions"] == ["Retry"]            # The way to settle it is offered.
    assert save["commit-recovered"] == SAVED                         # The same key returned the stored exchange.
    # Stopped, then retried while the original still runs: busy says nothing about the original's outcome.
    assert save["stopped"] == NOT_CONFIRMED
    assert save["retry-while-original-runs"] == NOT_CONFIRMED
    # Nor does any later refusal of the retry: only the stored exchange coming back settles it.
    assert save["retry-refused-still-open"] == NOT_CONFIRMED
    assert save["reconciled"] == SAVED
    # A first attempt the server refuses by name stored nothing, and says so.
    assert save["first-attempt-busy"] == NOT_SAVED and save["first-attempt-timeout"] == NOT_SAVED
    # Anything else establishes nothing either way.
    for label in ("first-attempt-internal-error", "first-attempt-account-unavailable",
                  "first-attempt-idempotency-conflict", "first-attempt-unknown-code", "first-attempt-gateway"):
        assert save[label] == NOT_CONFIRMED, label
    # Every retry reused its message's key; no message was sent under two keys.
    posts = [b for m, u, b in spaces_requests(result) if m == "POST" and u.endswith("/messages")]
    by_message = {}
    for body in posts:
        by_message.setdefault(body["message"], set()).add(body["client_request_id"])
    assert all(len(keys) == 1 for keys in by_message.values()) and len(by_message) == 9
    assert [b["message"] for b in posts].count("Still running on the server") == 4
    assert [b["message"] for b in posts].count("Committed, acknowledgement lost") == 2


def test_not_saved_is_claimed_only_for_refusals_that_precede_the_save():
    """Statically: the one place "not saved" comes from, and the codes that are never taken as proof."""
    source = APP_JS.read_text(encoding="utf-8")
    assert source.count('return "unsaved";') == 1 and source.count('"unsaved"') == 1
    assert 'if (!exchange.saveUnknown && status !== null && refusedBeforeSaving(status, data)) return "unsaved";' in source
    assert ('var NOT_SAVED_5XX = { model_provider_unavailable: true, service_unavailable: true, '
            'request_timeout: true };') in source
    refused = source[source.index("function refusedBeforeSaving"):source.index("function unconfirmedSaveState")]
    assert "database_unavailable" not in refused and "status !== 404" in refused
    assert 'code !== "idempotency_conflict"' in refused
    # The status is set from unconfirmedSaveState on every path that is not a confirmed save.
    send = source[source.index("function requestSpaceReply"):source.index("// ---- End & erase")]
    assert send.count("setSaveState(unconfirmedSaveState(exchange") == 6 and send.count('setSaveState("saved")') == 1
    assert 'setSaveState("unsaved")' not in source and 'setSaveState("unknown")' not in source


def test_an_empty_conversation_chosen_in_the_list_shows_what_the_server_holds_now(browser_results):
    """An empty conversation is opened only by choosing it (New conversation never reuses it): read from the server like
    any other, so it shows what another tab has saved in it since the list was read."""
    result = scenario(browser_results, "spaces_empty_opens_with_what_the_server_holds")
    reused = step(result, "reused-existing")
    # Read once from the server, with its messages and its current title; not entered as empty.
    calls = spaces_requests(result)
    assert calls[:4] == [
        ("GET", "/api/spaces?limit=1", None), ("GET", "/api/spaces?limit=50", None),
        ("GET", f"/api/spaces/{SPACE_A}/conversations?limit=50", None),
        ("GET", f"/api/spaces/{SPACE_A}/conversations/{CONV_A}?limit=100", None)]
    assert reused["save"] == SAVED
    assert reused["barText"].startswith("Space: Research, conversation: Question from the other tab Saved to your account")
    page = step(result, "reused-page")
    assert page["users"] == ["Question from the other tab"]
    assert page["assistants"][0]["text"].strip() == "Saved answer" and page["assistants"][0]["actions"] == ["Copy"]
    thread = step(result, "reused-thread")
    # The earlier-messages cursor is kept, the unsent draft is kept, and nothing was read twice.
    assert thread == {"label": "reused-thread", "earlier": 1, "draft": "An unsent draft", "requestCount": 4}
    # A conversation this page has just created is entered without a read: one POST, no GET of it.
    created = step(result, "created-new")
    assert created["save"] == ["auto", "Saves automatically", "status", True]
    assert step(result, "created-requests")["added"] == [f"POST /api/spaces/{SPACE_A}/conversations"]


def test_both_new_conversation_controls_share_one_creation_and_never_reuse():
    """Spaces conversation integrity (2026-12-05): the dialog's and the Space bar's New conversation both go through
    createConversation, the only creation request; neither reuses or reads an empty conversation, and the only entry
    without a read follows a 201 for the conversation this page's pending creation asked for."""
    source = APP_JS.read_text(encoding="utf-8")
    dialog = source[source.index("function createInSpaces"):source.index("/* Entering a Space conversation (Phase 4B")]
    bar = source[source.index("function newConversationInSpace"):source.index("/* ---- coming back from the account pages")]
    create = source[source.index("function createConversation"):source.index("function creationStep")]
    assert "openSpaceConversation(" not in dialog and "message_count === 0" not in dialog and "DEFAULT_TITLE" not in source
    assert dialog.count("createConversation(view.space, value, \"dialog\");") == 1
    assert bar.count('createConversation(open.space, "", "bar");') == 1 and "TURNS.length" not in bar
    assert source.count('spacesRequest("POST", spaceUrl(') == 1 and source.count("/conversations\"), title ?") == 1
    # Confirmed first over a temporary conversation, before anything is asked of the server; an earlier creation of
    # this account that has not ended (or is not reconciled) is said before that.
    assert dialog.index("creationRefusedFor(earlier)") < dialog.index("confirmLeavingTemporary(function () {")
    assert dialog.index("confirmLeavingTemporary(function () {") < dialog.index("createConversation(")
    # Both guards are taken before the request; every step of it runs through creationStep.
    assert create.index("var op = creating = CREATIONS[creationAccount()] = {") < create.index('spacesRequest("POST"')
    # The request itself, its bounded wait, its response, its answer and its failure.
    assert create.count("creationStep(op, function () {") == 5
    entry = "enterSpace(op.space, conversation, [], null, true);"
    assert source.count(entry) == 1
    present = source[source.index("function presentCreation"):source.index("function creationRefusedFor")]
    assert present.index('if (outcome === "created") {') < present.index("if (here) {") < present.index(entry)


@pytest.mark.parametrize("name", ["reasoning_unoffered", "reasoning_premium_unstated"])
def test_a_mode_no_plan_offers_is_never_called_premium(browser_results, name):
    """The server lists Deep neither for this account nor as something Premium adds (or does not say what
    Premium adds at all): it is unavailable, and nothing on the page says an upgrade would unlock it."""
    result = scenario(browser_results, name)
    start, clicked, opened = step(result, "start"), step(result, "deep-clicked"), step(result, "opened")
    assert start["unavailable"] == ["deep"] and start["checked"] == ["balanced"]
    assert start["titles"] == [["deep", "Deep reasoning isn’t available right now", 0, ", not available right now"]]
    assert clicked["checked"] == ["balanced"]
    assert clicked["note"] == "Deep reasoning isn’t available right now. Your message will use Balanced. Learn more"
    assert opened["tags"] == [["quick", None, False], ["balanced", None, False], ["deep", "Unavailable", True]]
    assert opened["note"] == ("Deep reasoning isn’t available right now. Choosing a mode never changes your plan: "
                              "your message always uses the mode shown as selected.")
    assert opened["explore"] is None                     # No way to "the plan" for something no plan has.
    shown = json.dumps([start, clicked, opened], ensure_ascii=False).lower()
    assert "premium" not in shown and "upgrade" not in shown
    (body,) = bodies(result)
    assert body["reasoning_mode"] == "balanced"


def test_the_page_itself_makes_no_premium_claim_about_a_mode():
    """The static page says nothing about which mode is part of Premium: only the server's answer does."""
    index = INDEX_HTML.read_text(encoding="utf-8")
    start = index.index('<dialog class="modes-dialog"')
    dialog = index[start:index.index("</dialog>", start)]
    assert "available with Kalillac Premium" not in dialog and ">Premium<" not in dialog
    assert dialog.count('class="modes-tag" data-mode-tag="') == 3 and dialog.count("hidden></span>") == 3
    assert '<span id="modes-dialog-plan"></span>' in dialog
    source = APP_JS.read_text(encoding="utf-8")
    assert "premiumModes = Array.isArray(data.premium) ? data.premium.filter(known) : [];" in source


def test_the_explanation_is_in_the_tab_order_without_touching_the_unavailable_mode(browser_results):
    result = scenario(browser_results, "reasoning_keyboard")
    start = step(result, "start")
    # No click has happened: the note is not on screen, yet it and Learn more are in the page, focusable.
    assert start["note"] is None and start["learn"] == ["BUTTON", "button", "Learn more", "dialog"]
    text_, width, tab_index, visibility = start["quietNote"]
    assert text_ == "Deep reasoning is part of Kalillac Premium. Your message will use Balanced. Learn more"
    assert width <= 1 and tab_index == 0 and visibility == "visible"
    # The arrow keys still skip the unavailable mode, and its sentence follows the selection.
    assert step(result, "arrow-path")["reached"] == ["quick", "balanced", "quick", "balanced"]
    assert step(result, "after-arrows")["checked"] == ["balanced"]
    focused = step(result, "learn-focused")
    assert focused["note"] == start["quietNote"][0] and focused["quietNote"] is None      # Now on screen.
    (body,) = bodies(result)
    assert body["reasoning_mode"] == "balanced"


def test_a_keyboard_alone_opens_and_closes_the_reasoning_explanation(tmp_path):
    """Real key presses in a real browser, from the page as it loads: no click, no script-set focus. Shift+Tab
    walks back from the message box to Learn more, Enter opens the explanation, Escape closes it and focus
    returns; then on from the picker: an arrow key (which skips Deep) and Tab reach it again."""
    from test_homepage_handoff import browser_page
    browser = find_browser()
    if browser is None:
        if os.name == "nt":
            pytest.fail(f"Microsoft Edge is required on Windows and was not found at {EDGE_WINDOWS}")
        pytest.skip("no supported Chromium-family browser is installed")

    def state(dt, session):
        result = dt.call("Runtime.evaluate", {"returnByValue": True, "expression": """(() => {
            const e = document.activeElement, d = document.getElementById('modes-dialog'),
                  n = document.getElementById('mode-note');
            return {focus: e ? (e.id || e.getAttribute('data-mode') || e.tagName) : null,
                    open: !!d && d.open, modal: !!d && d.open && d.matches(':modal'),
                    noteOnScreen: !!n && !n.hidden && !n.classList.contains('is-quiet') &&
                                  n.getBoundingClientRect().width > 100,
                    checked: [...document.querySelectorAll('.mode-option[aria-checked="true"]')].map(o => o.dataset.mode),
                    deep: document.querySelector('.mode-option[data-mode="deep"]').getAttribute('aria-disabled')};
        })()"""}, session)
        return result["result"]["value"]

    def press(dt, session, key, code, vk, shift=False):
        for kind in ("keyDown", "keyUp"):
            params = {"type": kind, "key": key, "code": code, "windowsVirtualKeyCode": vk,
                      "nativeVirtualKeyCode": vk, "modifiers": 8 if shift else 0}
            if key == "Enter" and kind == "keyDown":
                params["text"] = "\r"
            dt.call("Input.dispatchKeyEvent", params, session)
        time.sleep(0.15)

    with Harness() as harness, browser_page(browser, tmp_path, (1280, 800), False) as (dt, session):
        dt.call("Page.enable", {}, session)
        dt.call("Page.navigate", {"url": f"{harness.origin}/app/?scenario=reasoning_keyboard_live"}, session)
        deadline = time.monotonic() + 30
        while time.monotonic() < deadline:
            try:
                ready = state(dt, session)
            except (KeyError, RuntimeError):
                ready = None
            if ready and ready["deep"] == "true" and ready["focus"] == "composer-input":
                break
            time.sleep(0.1)
        start = state(dt, session)
        # As the page loads: the message box has focus, Deep is unavailable, nothing has been clicked.
        assert start == {"focus": "composer-input", "open": False, "modal": False, "noteOnScreen": False,
                         "checked": ["balanced"], "deep": "true"}
        back = []
        for _ in range(8):
            press(dt, session, "Tab", "Tab", 9, shift=True)
            back.append(state(dt, session)["focus"])
            if back[-1] == "mode-learn":
                break
        assert back[-1] == "mode-learn", back                 # Reached by the keyboard alone,
        assert "deep" not in back                             # and not by way of the unavailable mode.
        assert state(dt, session)["noteOnScreen"] is True     # Focused, it is on screen with its sentence.
        press(dt, session, "Enter", "Enter", 13)
        opened = state(dt, session)
        assert opened["open"] and opened["modal"] and opened["focus"] == "modes-close"
        press(dt, session, "Escape", "Escape", 27)
        closed = state(dt, session)
        assert not closed["open"] and closed["focus"] == "mode-learn" and closed["checked"] == ["balanced"]
        # From the picker: Shift+Tab to the selected mode, an arrow key (Deep is skipped), Tab to Learn more.
        press(dt, session, "Tab", "Tab", 9, shift=True)
        assert state(dt, session)["focus"] == "balanced"
        press(dt, session, "ArrowRight", "ArrowRight", 39)
        moved = state(dt, session)
        assert moved["focus"] == "quick" and moved["checked"] == ["quick"]
        press(dt, session, "Tab", "Tab", 9)
        assert state(dt, session)["focus"] == "mode-learn"
        press(dt, session, "Enter", "Enter", 13)
        assert state(dt, session)["open"] is True
        press(dt, session, "Tab", "Tab", 9)                   # Inside the modal dialog, Tab stays inside it.
        assert state(dt, session)["focus"] in ("modes-close", "modes-explore", "BODY", "modes-dialog")
        press(dt, session, "Escape", "Escape", 27)
        end = state(dt, session)
        assert not end["open"] and end["focus"] == "mode-learn" and end["checked"] == ["quick"]
        assert harness.unexpected == []


# --- Phase 4C.2: the signed-in customer's greeting ------------------------------------------------------------

def test_a_signed_in_customer_is_greeted_by_name_above_the_question(browser_results):
    result = scenario(browser_results, "spaces_greeting_1280x800")
    for label, theme in (("named", "light"), ("named-dark", "dark")):
        state = step(result, label)
        assert (state["theme"], state["hidden"], state["text"], state["name"], state["elements"]) == \
            (theme, False, "Hey there, FoxTrout!", "FoxTrout", 1), state
        assert state["contrast"] >= 4.5 and state["isolated"] == "isolate" and state["inside"], state
    # Asked once, after the Spaces answer showed an account, as a plain same-origin read.
    assert result["meRequests"] == [{"url": "/api/account/me", "method": "GET", "credentials": "same-origin",
                                     "cache": "no-store", "redirect": "error", "body": None}]
    # Once the conversation starts the empty workspace (and its greeting) is gone, and the name is never sent.
    assert step(result, "conversation")["emptyShown"] is False
    sent = step(result, "sent")
    assert "FoxTrout" not in sent["threadText"]
    assert sent["assistants"][0]["text"].strip() == "An answer."
    chat = [r for r in result["requests"] if r["url"] == "/api/chat"]
    assert chat and all("FoxTrout" not in json.dumps(r) for r in result["requests"])


@pytest.mark.parametrize("name", ["spaces_greeting_long_360x640", "spaces_greeting_long_words_360x640"])
def test_a_long_name_wraps_inside_the_workspace_on_a_phone(browser_results, name):
    state = step(scenario(browser_results, name), "long")
    assert state["hidden"] is False and len(state["name"]) == 32
    assert state["inside"] and state["pageFits"] and state["lines"] >= 1, state


@pytest.mark.parametrize("name", ["spaces_greeting_markup", "spaces_greeting_override", "spaces_greeting_unavailable"])
def test_an_unexpected_or_missing_name_greets_nobody(browser_results, name):
    """A name the server would never give (markup, a direction override) or no answer: no greeting at all, nothing
    rendered from it, and the workspace exactly as for anyone else."""
    state = step(scenario(browser_results, name), "refused")
    assert (state["hidden"], state["text"], state["images"], state["ran"], state["meRequests"]) == \
        (True, "", 0, "undefined", 1), state


def test_a_page_left_and_returned_to_forgets_the_name_at_once_and_asks_again(browser_results):
    result = scenario(browser_results, "spaces_greeting_restored")
    assert step(result, "first")["name"] == "FoxTrout"
    assert step(result, "hidden-on-leaving")["value"] is True              # Gone before the page is cached.
    at_once = step(result, "restored-at-once")
    assert (at_once["hidden"], at_once["text"]) == (True, "")              # Before any answer: no name at all.
    assert step(result, "restored-answered")["name"] == "NovaRaven"         # Whoever is signed in now.
    # The same account (the server names the same id): the page stays (Phase 4C.2 protected-state correction).
    assert step(result, "restored-answered")["replacements"] == []
    gone = step(result, "signed-out-elsewhere")
    assert (gone["hidden"], gone["text"], gone["meRequests"]) == (True, "", 3)
    # Signed out: nothing of the account comes back; the page asks to be replaced by a new /app/ (the harness keeps
    # it, to be read), and returning again asks nothing more.
    assert gone["replacements"] == ["/app/"]
    assert step(result, "not-asked-again")["meRequests"] == 3
    assert result["replacements"] == ["/app/"]


def test_visitors_and_deployments_without_accounts_see_the_workspace_unchanged(browser_results):
    # Deployments without accounts never ask who is signed in.
    for name in ("spaces_not_offered", "success", "spaces_create"):
        result = scenario(browser_results, name)
        assert result["meRequests"] == [], name
    # Phase 4C.2 frontend authentication corrections: an accounts deployment asks exactly once as it loads, with or
    # without Spaces and for a visitor too (that answer alone establishes whom the page shows); a visitor's page then
    # shows no greeting and asks nothing more.
    for name in ("spaces_signed_out_accounts", "accounts_offered"):
        result = scenario(browser_results, name)
        assert len(result["meRequests"]) == 1, name
        assert all((r["url"], r["method"], r["credentials"], r["body"]) == ("/api/account/me", "GET", "same-origin", None)
                   for r in result["meRequests"]), name
    # A signed-in account with no name (a server without profiles): asked on load and again each time the empty
    # workspace comes back (moving between Space conversations here), never reshowing a remembered name; only
    # plain same-origin reads, and no greeting.
    menu = scenario(browser_results, "spaces_account_menu")
    assert len(menu["meRequests"]) >= 1
    assert all((r["url"], r["method"], r["credentials"], r["body"]) == ("/api/account/me", "GET", "same-origin", None)
               for r in menu["meRequests"])
    texts = [s["threadText"] for s in menu["steps"] if "threadText" in s]
    assert texts and not any("Hey there" in t for t in texts)
    markup = (FRONTEND / "index.html").read_text(encoding="utf-8")
    assert '<p class="empty-greeting" id="empty-greeting" hidden></p>' in markup


def test_the_greeting_code_renders_text_only_and_stores_nothing():
    source = (FRONTEND / "app.js").read_text(encoding="utf-8")
    block = source[source.index("function hideGreeting()"):source.index("if (ACCOUNTS_OFFERED) {\n    ERROR_OUTCOMES")]
    assert "innerHTML" not in block and "insertAdjacentHTML" not in block
    assert "textContent = name" in block and 'createElement("bdi")' in block
    assert "Storage" not in block and "cookie" not in block


# --- Phase 4C.2 corrections: a hidden tab, a stale or failed answer, never keeps a name ----------------------

def greeted(state, name):
    return (state["hidden"], state["text"], state["name"]) == (False, f"Hey there, {name}!", name)


def neutral(state):
    return state["hidden"] is True and state["text"] == "" and state["name"] is None


def test_hiding_the_tab_removes_the_name_and_a_quick_return_asks_again(browser_results):
    result = scenario(browser_results, "spaces_greeting_hide_return")
    assert greeted(step(result, "first"), "FoxTrout") and step(result, "first")["meRequests"] == 1
    assert neutral(step(result, "quick-return-hidden"))                  # Gone the moment the tab is hidden.
    at_once = step(result, "quick-return-shown-at-once")
    assert neutral(at_once) and at_once["meRequests"] == 2               # Shown again: asked, nothing shown yet.
    assert greeted(step(result, "quick-return-answered"), "FoxTrout")    # Within 15 s, still asked and answered.
    rapid = step(result, "rapid")
    assert greeted(rapid, "FoxTrout") and rapid["meRequests"] == 4      # One question per return; the last counts.
    assert step(result, "draft")["value"] == "An unsent draft"          # The draft is never touched.


def test_another_account_signed_in_while_hidden_is_the_only_name_shown(browser_results):
    result = scenario(browser_results, "spaces_greeting_switched_while_hidden")
    assert greeted(step(result, "first"), "FoxTrout")
    assert neutral(step(result, "switched-hidden")) and neutral(step(result, "switched-shown-at-once"))
    assert greeted(step(result, "switched-answered"), "NovaRaven")


@pytest.mark.parametrize("name,labels", [
    ("spaces_greeting_unavailable_on_return", ["unavailable"]),
    ("spaces_greeting_signed_out_on_return", ["signed-out", "after-sign-out"]),
    ("spaces_greeting_malformed_on_return", ["not-json", "wrong-shape", "html"]),
])
def test_an_unavailable_unauthorized_or_malformed_answer_leaves_no_name(browser_results, name, labels):
    result = scenario(browser_results, name)
    assert greeted(step(result, "first"), "FoxTrout")
    for label in labels:
        for phase in ("hidden", "shown-at-once", "answered"):
            assert neutral(step(result, f"{label}-{phase}")), (label, phase)
    if name == "spaces_greeting_signed_out_on_return":
        assert step(result, "after-sign-out-answered")["meRequests"] == 2   # Signed out: nothing more is asked.
        # Nothing of the account comes back: the page asks once to be replaced by a new /app/ (Phase 4C.2
        # protected-state correction). An unavailable or malformed answer leaves it as it is, neutral.
        assert result["replacements"] == ["/app/"]
    else:
        assert result["replacements"] == []
    if name == "spaces_greeting_malformed_on_return":
        assert step(result, "html-answered")["meRequests"] == 4


def test_an_answer_arriving_after_the_tab_was_hidden_again_shows_nothing(browser_results):
    result = scenario(browser_results, "spaces_greeting_late_after_hide")
    assert neutral(step(result, "late-while-hidden"))
    current = step(result, "current")
    assert greeted(current, "FoxTrout") and current["meRequests"] == 3


def test_overlapping_answers_in_the_wrong_order_show_only_the_newest(browser_results):
    result = scenario(browser_results, "spaces_greeting_out_of_order")
    assert greeted(step(result, "newest"), "NovaRaven")
    assert greeted(step(result, "older-arrived-last"), "NovaRaven")


def test_signing_out_while_a_question_is_pending_removes_the_name_for_good(browser_results):
    result = scenario(browser_results, "spaces_greeting_sign_out_pending")
    assert greeted(step(result, "first"), "FoxTrout")
    assert neutral(step(result, "signing-out"))
    assert neutral(step(result, "pending-answered"))


# --- Phase 5 navigation: My Spaces beside the conversation and in the drawer -----------------------------------------

NAV_LIST = "/api/spaces?limit=50"
LONG_SPACE = "A Space whose name is long enough to need a second line in the side panel"
NAV_RESEARCH = f"/api/spaces/{SPACE_A}/conversations?limit=50"


def test_my_spaces_lists_the_spaces_beside_the_conversation_and_opens_one_in_place(browser_results):
    result = scenario(browser_results, "spaces_nav_side_1280x800")
    loaded = step(result, "loaded")
    assert loaded["sideShown"] and loaded["panelShown"] and loaded["toggle"] == ["true", "Hide My Spaces"]
    assert not loaded["menuButtonShown"] and loaded["spacesButtonShown"] and loaded["overflow"] <= 0
    assert [s_[:2] for s_ in loaded["spaces"]] == [["Research", "false"], [LONG_SPACE, "false"]]
    # Long names wrap in full (no ellipsis, nothing to hover); every row is a 44 px target; counts are spoken.
    long_name = loaded["spaceNames"][1]
    assert long_name["fits"] and long_name["lines"] >= 2 and all(n["height"] >= 44 for n in loaded["spaceNames"])
    assert loaded["spaceNames"][0]["text"] == "Research2, 2 conversations"
    # Its own read, in the background; nothing in the customer's queue but the Spaces question.
    assert loaded["navRequests"] == [NAV_LIST] and loaded["requests"] == ["GET /api/spaces?limit=1"]
    expanded = step(result, "expanded")
    assert expanded["spaces"][0][:2] == ["Research", "true"]
    assert [c[0] for c in expanded["conversations"]] == ["Plan", "Budget"] and expanded["manage"] == ["Manage Space: Research"]
    assert expanded["navRequests"] == [NAV_LIST, NAV_RESEARCH]


def test_choosing_in_my_spaces_over_a_temporary_conversation_asks_and_cancel_keeps_everything(browser_results):
    result = scenario(browser_results, "spaces_nav_side_1280x800")
    asked = step(result, "asked")
    assert asked["leaveOpen"] and not asked["barShown"] and asked["requests"][-1] == "POST /api/chat"
    cancelled = step(result, "cancelled")
    assert not cancelled["leaveOpen"] and not cancelled["barShown"]
    assert cancelled["users"] == ["A temporary question"] and cancelled["draft"] == "An unsent draft"
    assert cancelled["requests"] == asked["requests"]                         # Nothing was read or sent.


def test_hiding_my_spaces_abandons_a_conversation_still_opening(browser_results):
    result = scenario(browser_results, "spaces_nav_side_1280x800")
    pending = step(result, "pending")
    assert pending["busy"] == "true" and all(c[2] == "true" for c in pending["conversations"])
    assert pending["status"] == "Opening…" and not pending["barShown"]
    hidden = step(result, "hidden")
    assert not hidden["panelShown"] and hidden["toggle"] == ["false", "Show My Spaces"] and hidden["focused"] == "spaces-side-toggle"
    assert hidden["busy"] is None and not hidden["barShown"] and hidden["draft"] == "An unsent draft"
    late = step(result, "late-answer")
    # The answer arrived after the panel was hidden: nothing was entered, the temporary conversation is as it was.
    assert not late["barShown"] and late["users"] == ["A temporary question"] and late["draft"] == "An unsent draft"
    shown = step(result, "shown-again")
    assert shown["panelShown"] and shown["navRequests"].count(NAV_LIST) == 2       # Read again when shown again.


def test_a_conversation_chosen_in_my_spaces_opens_with_focus_in_the_message_box(browser_results):
    result = scenario(browser_results, "spaces_nav_side_1280x800")
    entered = step(result, "entered")
    assert entered["barShown"] and (entered["barName"], entered["barTitle"]) == ("Research", "Plan")
    assert entered["users"] == ["Plan question"] and entered["draft"] == "An unsent draft"   # The typed text stays.
    assert entered["focused"] == "composer-input"                   # Not taken back by a late close event.
    assert entered["conversations"][0] == ["Plan", "true", None] and entered["spaces"][0][2]
    assert entered["requests"][-1] == f"GET /api/spaces/{SPACE_A}/conversations/{CONV_A}?limit=100"


def test_hiding_my_spaces_in_a_space_changes_nothing_but_the_panel(browser_results):
    result = scenario(browser_results, "spaces_nav_side_1280x800")
    hidden, shown = step(result, "hidden-in-space"), step(result, "shown-in-space")
    for snap in (hidden, shown):
        assert snap["barShown"] and (snap["barName"], snap["barTitle"]) == ("Research", "Plan"), snap["label"]
        assert snap["users"] == ["Plan question"] and snap["draft"] == "A draft in Plan", snap["label"]
        assert snap["focused"] == "spaces-side-toggle", snap["label"]
    assert not hidden["panelShown"] and shown["panelShown"]
    assert hidden["mode"] == shown["mode"] and hidden["scrollTop"] == shown["scrollTop"]
    # Nothing was sent or read for the conversation by hiding or showing the panel.
    assert [r for r in shown["requests"] if "/messages" in r] == []


def test_a_late_choice_never_replaces_the_conversation_after_a_send_an_exit_or_the_dialog(browser_results):
    result = scenario(browser_results, "spaces_nav_late_1280x800")
    assert step(result, "in-plan")["barTitle"] == "Plan"
    assert step(result, "budget-pending")["busy"] == "true"
    after_send = step(result, "after-send")
    assert after_send["barTitle"] == "Plan" and after_send["users"][-1] == "A question in Plan" and after_send["busy"] is None
    posts = [r for r in after_send["requests"] if r.startswith("POST")]
    assert posts == [f"POST /api/spaces/{SPACE_A}/conversations/{CONV_A}/messages"]
    after_exit = step(result, "after-exit")
    assert not after_exit["barShown"] and after_exit["users"] == []
    after_dialog = step(result, "after-dialog")
    assert not after_dialog["barShown"] and after_dialog["spacesOpen"]


def test_the_drawer_opens_from_the_menu_button_and_escape_abandons_what_is_opening(browser_results):
    result = scenario(browser_results, "spaces_nav_drawer_390x844")
    loaded = step(result, "loaded")
    # A phone: the menu button, no side panel, no header Spaces button; nothing read until the drawer opens.
    assert loaded["menuButtonShown"] and not loaded["sideShown"] and not loaded["spacesButtonShown"]
    assert loaded["navRequests"] == [] and loaded["overflow"] <= 0
    opened = step(result, "opened")
    assert opened["drawerOpen"] and opened["navRequests"] == [NAV_LIST]
    assert [s_[0] for s_ in opened["spaces"]] == ["Research", LONG_SPACE] and opened["focused"] == "spaces-drawer-close"
    assert opened["planCard"] is None                     # No plan stated by the server here: none shown.
    pending = step(result, "pending")
    assert pending["status"] == "Opening…" and pending["busy"] == "true"
    escaped = step(result, "escaped")
    assert not escaped["drawerOpen"] and escaped["focused"] == "nav-menu-btn" and not escaped["barShown"]
    late = step(result, "late-answer")
    assert not late["drawerOpen"] and not late["barShown"] and late["focused"] == "nav-menu-btn"


def test_the_drawer_opens_a_conversation_marks_it_and_closing_it_changes_nothing(browser_results):
    result = scenario(browser_results, "spaces_nav_drawer_390x844")
    entered = step(result, "entered")
    assert not entered["drawerOpen"] and entered["barShown"] and entered["barTitle"] == "Plan"
    assert entered["focused"] == "composer-input"
    reopened = step(result, "reopened")
    assert reopened["drawerOpen"] and reopened["conversations"][0][:2] == ["Plan", "true"]
    assert reopened["focused"] == f"c:{SPACE_A}:{CONV_A}"          # The conversation on screen.
    closed = step(result, "closed")
    assert not closed["drawerOpen"] and closed["focused"] == "nav-menu-btn"
    assert closed["barShown"] and closed["barTitle"] == "Plan" and closed["draft"] == "A draft in Plan"
    assert closed["users"] == ["Plan question"]


def test_the_spaces_dialog_returns_focus_to_its_opener_and_never_takes_it_back(browser_results):
    result = scenario(browser_results, "spaces_nav_focus_1280x800")
    assert step(result, "dismissed-from-conversations")["focused"] == "space-conversations"
    chosen = step(result, "chosen-in-dialog")
    assert chosen["barTitle"] == "Budget" and chosen["focused"] == "composer-input" and not chosen["spacesOpen"]
    assert step(result, "closed-from-header")["focused"] == "spaces-btn"
    assert step(result, "crumb-opened")["spacesOpen"]
    assert step(result, "crumb-dismissed")["focused"] == "space-bar-space"


def test_my_spaces_markup_is_fixed_copy_and_names_are_text():
    page = INDEX_HTML.read_text(encoding="utf-8")
    source = APP_JS.read_text(encoding="utf-8")
    assert 'id="spaces-side" aria-label="My Spaces" hidden' in page
    assert '<dialog class="spaces-drawer" id="spaces-drawer" aria-labelledby="spaces-drawer-title">' in page
    assert '<dialog class="space-ask" id="space-ask" aria-labelledby="space-ask-title" aria-describedby="space-ask-text">' in page
    # The drawer's notes are fixed copy; the plan line is filled only from the server's stated plan.
    assert "Keep conversations organized by project. Each Space can have its own instructions." in page
    assert 'drawerPlanText.textContent = PLAN_TIER === "paid" ? "Your plan: Kalillac Premium" : known ? "Your plan: Free" : "";' in source
    # Names from the server are only ever set as text in My Spaces.
    nav = source[source.index("/* ---- My Spaces: the wide screen"):source.index("if (SPACES_OFFERED && spacesTemplate")]
    assert "innerHTML" not in nav and "insertAdjacentHTML" not in nav


# ---- Spaces conversation integrity (2026-12-05) -----------------------------------------------------------------
# The Space bar's and the Conversations dialog's New conversation are one creation for the page (createConversation).
# Each scenario's server answers are scripted and released by name, so every completion order is explicit.

CONV_NEW = "66666666-6666-4666-8666-666666666666"
CONV_NEW2 = "77777777-7777-4777-8777-777777777777"
CONV_C = "88888888-8888-4888-8888-888888888888"
CONVS = f"/api/spaces/{SPACE_A}/conversations"
CREATE = f"POST {CONVS}"
CREATING = "Creating conversation…"
CREATE_FAILED = "Kalillac couldn't create that. Please check the name and try again."
CREATE_UNCERTAIN = ("Kalillac couldn't confirm that the new conversation was created. "
                    "Check this Space's conversations before you create another.")
AUTO = ["auto", "Saves automatically"]
SAVED_NOW = ["saved", "Saved to your account"]
PROMPT = "Find this week’s biggest technology stories"


def creation_steps(result):
    return {s_["label"]: s_ for s_ in result["steps"] if "newDisabled" in s_}


def creations(state):
    return [r for r in state["requests"] if r == CREATE]


def creation_bodies(state):
    return [state["bodies"][i] for i, r in enumerate(state["requests"]) if r == CREATE]


def message_posts(state):
    return [r for r in state["requests"] if r.startswith("POST ") and r.endswith("/messages")]


def body_of(state, request):
    return state["bodies"][state["requests"].index(request)]


def test_nothing_is_sent_while_a_new_conversation_is_created_and_the_draft_goes_to_it(browser_results):
    """F1: Enter, Send and the form while the Space bar's New conversation is pending send nothing (in the baseline
    the message went to the conversation being replaced); the draft stays and is sent to the new conversation."""
    s = creation_steps(scenario(browser_results, "spaces_create_send_while_pending"))
    draft = "Draft for the new conversation"
    assert s["before"]["save"] == SAVED_NOW and s["before"]["barTitle"] == "Plan"
    pending = s["pending"]
    assert pending["save"] == ["creating", CREATING] and pending["newDisabled"] and pending["sendDisabled"]
    assert pending["barTitle"] == "Plan" and pending["users"] == ["Earlier question"] and pending["draft"] == draft
    attempted = s["attempted"]
    assert message_posts(attempted) == [] and creations(attempted) == [CREATE] and body_of(attempted, CREATE) == {}
    assert attempted["draft"] == draft and attempted["users"] == ["Earlier question"] and attempted["barTitle"] == "Plan"
    assert attempted["save"] == ["creating", CREATING]
    entered = s["entered"]
    assert entered["barShown"] and entered["barTitle"] == "" and entered["users"] == [] and entered["draft"] == draft
    assert entered["save"] == AUTO and not entered["newDisabled"] and not entered["sendDisabled"]
    assert creations(entered) == [CREATE] and message_posts(entered) == []
    sent = s["sent"]
    assert message_posts(sent) == [f"POST {CONVS}/{CONV_NEW}/messages"]
    assert body_of(sent, f"POST {CONVS}/{CONV_NEW}/messages")["message"] == draft
    assert sent["users"] == [draft] and sent["save"] == SAVED_NOW


def test_new_conversation_from_named_and_unnamed_empty_ones_creates_and_an_example_waits(browser_results):
    """F1 + F2: from a named empty conversation, then an unnamed empty one, New conversation creates a distinct one each
    time (the baseline stayed put); an example prompt chosen while one is pending fills the box and is not sent."""
    s = creation_steps(scenario(browser_results, "spaces_create_from_empty_with_prompt"))
    named = s["named-empty"]
    assert named["barTitle"] == "Kickoff" and named["users"] == [] and creation_bodies(named) == [{"title": "Kickoff"}]
    pending = s["pending"]
    assert creations(pending) == [CREATE, CREATE] and pending["save"] == ["creating", CREATING]
    held = s["prompt-held"]
    assert held["draft"] == PROMPT and message_posts(held) == [] and held["sendDisabled"] and held["barTitle"] == "Kickoff"
    unnamed = s["unnamed-empty"]
    assert unnamed["barTitle"] == "" and unnamed["users"] == [] and unnamed["save"] == AUTO and unnamed["draft"] == PROMPT
    second = s["second"]
    assert creation_bodies(second) == [{"title": "Kickoff"}, {}, {}] and second["draft"] == PROMPT
    assert second["barTitle"] == "" and second["save"] == AUTO and message_posts(second) == []
    sent = s["sent"]
    assert message_posts(sent) == [f"POST {CONVS}/{CONV_NEW2}/messages"]
    assert body_of(sent, f"POST {CONVS}/{CONV_NEW2}/messages")["message"] == PROMPT and sent["users"] == [PROMPT]


def test_the_dialogs_new_conversation_never_reuses_empty_conversations(browser_results):
    """F2: beside empty conversations (the server's default title, untitled, named) the dialog's New conversation
    creates, untitled and then titled; none of the empty ones is read, changed or removed."""
    s = creation_steps(scenario(browser_results, "spaces_create_never_reuses"))
    pending = s["pending"]
    assert pending["spacesOpen"] and pending["status"] == CREATING and pending["startMarked"] == "true"
    assert creations(pending) == [CREATE] and creation_bodies(pending) == [{}] and pending["newDisabled"]
    entered = s["entered"]
    assert entered["barShown"] and entered["barTitle"] == "" and not entered["spacesOpen"] and entered["save"] == AUTO
    listed = s["listed-after"]
    assert listed["dialogItems"] == [["Untitled conversationOpen now0 messages", "true"],
                                     ["New conversation0 messages", None], ["Untitled conversation0 messages", None],
                                     ["Kickoff0 messages", None]]
    named = s["named"]
    assert named["barTitle"] == "Launch plan" and creation_bodies(named) == [{}, {"title": "Launch plan"}]
    for conv in (CONV_A, CONV_B, CONV_C):
        assert not any(conv in r for r in named["requests"]), conv
    assert not any(r.startswith(("DELETE", "PATCH", "PUT")) for r in named["requests"])


@pytest.mark.parametrize("name,first_title", [("spaces_create_overlap_bar_first", None),
                                              ("spaces_create_overlap_dialog_first", "Dialog title")])
def test_both_new_conversation_controls_share_one_creation(browser_results, name, first_title):
    """F3: whichever control is first, the other (and repeated presses of either) makes no request while it is pending;
    one creation, its own title, the draft kept. (In the baseline the Space bar first let the dialog create a second.)"""
    s = creation_steps(scenario(browser_results, name))
    pending, entered = s["pending"], s["entered"]
    assert creations(pending) == [CREATE] and creation_bodies(pending) == [{"title": first_title} if first_title else {}]
    assert pending["status"] == CREATING and pending["save"] == ["creating", CREATING] and pending["newDisabled"]
    assert pending["startMarked"] == "true" and pending["barTitle"] == "Plan"
    assert pending["titleField"] == ("Second title" if first_title is None else "Dialog title")
    assert pending["draft"] == "Draft kept through both"
    assert entered["barTitle"] == (first_title or "") and not entered["spacesOpen"] and entered["users"] == []
    assert entered["draft"] == "Draft kept through both" and entered["save"] == AUTO
    assert creations(entered) == [CREATE] and message_posts(entered) == []
    if "settled" in s:
        assert creations(s["settled"]) == [CREATE] and s["settled"]["barTitle"] == ""


def test_lists_read_before_a_creation_never_hide_it_or_its_selection(browser_results):
    """F4: My Spaces' conversations, and its counts, read before a creation was confirmed and answered after it, never
    hide the new conversation, unmark it or undercount it; the dialog, the bar and the save status agree; reopening
    the conversation before and the created one works."""
    s = creation_steps(scenario(browser_results, "spaces_create_stale_lists_1280x800"))
    research = "Research"
    plan, budget = [f"c:{SPACE_A}:{CONV_A}", "Plan"], [f"c:{SPACE_A}:{CONV_B}", "Budget"]
    new, new2 = [f"c:{SPACE_A}:{CONV_NEW}", "Untitled conversation"], [f"c:{SPACE_A}:{CONV_NEW2}", "Untitled conversation"]
    assert s["in-plan"]["side"] == [plan + ["true"], budget + [None]] and s["in-plan"]["sideCounts"][0] == [research, "2"]
    for label in ("created", "after-old-list"):
        state = s[label]
        assert state["side"] == [new + ["true"], plan + [None], budget + [None]], (label, state["side"])
        assert state["sideCounts"][0] == [research, "3"] and state["barTitle"] == "" and state["save"] == AUTO, label
    for label in ("created-2", "after-old-spaces", "relisted"):
        state = s[label]
        assert state["side"] == [new2 + ["true"], new + [None], plan + [None], budget + [None]], (label, state["side"])
        assert state["sideCounts"][0] == [research, "4"] and state["save"] == AUTO, label
    # The Spaces list answered with the count from before the creation was read again, not shown.
    assert s["after-old-spaces"]["navRequests"].count("/api/spaces?limit=50") == 4
    dialog = s["dialog"]
    assert dialog["dialogItems"] == [["Untitled conversationOpen now0 messages", "true"],
                                     ["Untitled conversation0 messages", None], ["Plan2 messages", None],
                                     ["Budget2 messages", None]]
    assert creations(dialog) == [CREATE, CREATE] and message_posts(dialog) == []
    reopened = s["reopened-plan"]
    assert reopened["barTitle"] == "Plan" and reopened["users"] == ["Plan question"] and reopened["save"] == SAVED_NOW
    assert reopened["side"] == [new2 + [None], new + [None], plan + ["true"], budget + [None]]
    again = s["reopened-new"]
    assert again["barTitle"] == "" and again["users"] == [] and again["save"] == AUTO
    assert again["side"] == [new2 + [None], new + ["true"], plan + [None], budget + [None]]
    assert again["requests"][-1] == f"GET {CONVS}/{CONV_NEW}?limit=100" and again["sideCounts"][0] == [research, "4"]


@pytest.mark.parametrize("label,text,creations_so_far", [
    ("uncertain-503", CREATE_UNCERTAIN, 1), ("uncertain-relisted", CREATE_UNCERTAIN, 1),
    ("refused-409", CREATE_FAILED, 2), ("lost", CREATE_UNCERTAIN, 3), ("thrown", CREATE_UNCERTAIN, 4),
    ("unreadable", CREATE_UNCERTAIN, 5), ("malformed", CREATE_UNCERTAIN, 6), ("dialog-refused", CREATE_FAILED, 7)])
def test_a_failed_creation_is_said_until_dismissed_and_keeps_everything(browser_results, label, text, creations_so_far):
    """F5: a confirmed refusal (4xx) and an uncertain outcome (5xx, no answer, an exception, an unreadable or invalid
    201) are said differently, in the Space's list, and stay said when it is read again; nothing is retried; the
    conversation on screen, its save status, the draft and the typed title are kept, and the guard is released."""
    state = creation_steps(scenario(browser_results, "spaces_create_failures"))[label]
    assert state["spacesOpen"] and state["dialogTitle"] == "Research" and state["status"] == text
    assert state["tone"] == "problem" and len(creations(state)) == creations_so_far
    assert state["barTitle"] == "Plan" and state["users"] == ["Earlier question"] and state["save"] == SAVED_NOW
    assert state["draft"] == "Keep this draft" and not state["newDisabled"] and not state["sendDisabled"]
    assert state["titleField"] == ("Launch plan" if label == "dialog-refused" else "")
    assert message_posts(state) == []


def test_after_failures_the_next_creation_works_and_the_draft_goes_to_it(browser_results):
    s = creation_steps(scenario(browser_results, "spaces_create_failures"))
    created, sent = s["created"], s["sent"]
    assert created["barTitle"] == "Launch plan" and created["users"] == [] and created["save"] == AUTO
    assert created["draft"] == "Keep this draft" and not created["spacesOpen"] and created["status"] == ""
    assert creation_bodies(created)[-2:] == [{"title": "Launch plan"}, {"title": "Launch plan"}]
    assert len(creations(created)) == 8
    assert message_posts(sent) == [f"POST {CONVS}/{CONV_NEW}/messages"] and sent["users"] == ["Keep this draft"]
    assert sent["save"] == SAVED_NOW


def test_a_pending_message_save_is_never_interrupted_or_redirected(browser_results):
    s = creation_steps(scenario(browser_results, "spaces_create_while_saving"))
    assert s["saving"]["save"] == ["working", "Generating…"]
    waiting = s["new-while-saving"]
    assert creations(waiting) == [] and waiting["barTitle"] == "Plan" and waiting["save"] == ["working", "Generating…"]
    assert message_posts(waiting) == [f"POST {CONVS}/{CONV_A}/messages"]
    assert s["saved"]["save"] == SAVED_NOW and s["saved"]["users"] == ["Earlier question", "Question for Plan"]
    assert s["entered"]["users"] == [] and s["entered"]["save"] == AUTO and creations(s["entered"]) == [CREATE]
    assert message_posts(s["sent-new"]) == [f"POST {CONVS}/{CONV_A}/messages", f"POST {CONVS}/{CONV_NEW}/messages"]
    assert s["sent-new"]["users"] == ["Question for the new one"] and s["sent-new"]["save"] == SAVED_NOW


def test_exit_space_while_creating_never_enters_the_late_conversation(browser_results):
    s = creation_steps(scenario(browser_results, "spaces_create_exit_while_pending_1280x800"))
    plan, budget = [f"c:{SPACE_A}:{CONV_A}", "Plan"], [f"c:{SPACE_A}:{CONV_B}", "Budget"]
    assert s["pending"]["save"] == ["creating", CREATING] and s["pending"]["sendDisabled"]
    left = s["left"]
    assert not left["barShown"] and left["draft"] == "Draft after leaving" and not left["sendDisabled"]
    late = s["late-created"]
    assert not late["barShown"] and late["users"] == [] and late["draft"] == "Draft after leaving"
    assert late["side"] == [[f"c:{SPACE_A}:{CONV_NEW}", "Untitled conversation", None], plan + [None], budget + [None]]
    assert late["sideCounts"][0] == ["Research", "3"] and not late["newDisabled"]
    sent = s["sent-temporary"]
    assert sent["requests"][-1] == "POST /api/chat" and message_posts(sent) == [] and sent["users"] == ["Draft after leaving"]


def test_an_account_change_while_creating_ends_the_wait_and_enters_nothing(browser_results):
    result = scenario(browser_results, "spaces_greeting_creation_account_switch")
    s = creation_steps(result)
    assert s["pending"]["save"] == ["creating", CREATING] and s["pending"]["newDisabled"]
    switched, late = s["switched"], s["late-answer"]
    assert result["replacements"] == ["/app/"]
    assert not switched["newDisabled"] and switched["save"] != ["creating", CREATING]
    assert not switched["barShown"] and switched["users"] == [] and switched["draft"] == ""
    # The request stays the account's (its bounded wait still armed) until it is answered; that late answer, to the
    # other account's page, changes nothing on it, and nothing was sent.
    assert switched["armedTimers"] == 1 and late["armedTimers"] == 0
    unchanged = lambda state: {k: v for k, v in state.items() if k not in ("label", "armedTimers")}
    assert unchanged(late) == unchanged(switched)
    assert creations(late) == [CREATE] and message_posts(late) == []


# --- Spaces lifecycle completion (2026-12-05) -----------------------------------------------------------------------
PLAN_KEY, BUDGET_KEY = f"c:{SPACE_A}:{CONV_A}", f"c:{SPACE_A}:{CONV_B}"
NEW_KEY, NEW2_KEY = f"c:{SPACE_A}:{CONV_NEW}", f"c:{SPACE_A}:{CONV_NEW2}"
LIST_READ = f"GET {CONVS}?limit=50"


def waiting(state):
    """The customer is waiting for a creation: nothing can be sent and neither control creates."""
    return state["save"] == ["creating", CREATING] and state["sendDisabled"] and state["newDisabled"]


def test_an_account_check_while_creating_opens_it_once_the_same_account_is_confirmed(browser_results):
    s = creation_steps(scenario(browser_results, "spaces_greeting_creation_reconfirm"))
    draft = "Draft for the new conversation"
    for label in ("pending", "covered", "answered-while-covered"):
        assert waiting(s[label]), label
        assert s[label]["barTitle"] == "Plan" and s[label]["draft"] == draft and creations(s[label]) == [CREATE]
    # Answered during the check: not opened, nothing sent, until the same account is confirmed.
    assert s["answered-while-covered"]["users"] == ["Earlier question"] and message_posts(s["answered-while-covered"]) == []
    confirmed = s["confirmed"]
    assert confirmed["users"] == [] and confirmed["save"] == AUTO and confirmed["draft"] == draft
    assert not confirmed["sendDisabled"] and not confirmed["newDisabled"]
    assert message_posts(s["sent"]) == [f"POST {CONVS}/{CONV_NEW}/messages"] and s["sent"]["users"] == [draft]
    # A check answered while the next creation is pending leaves it pending; another press makes no request.
    again = s["reconfirmed-while-pending"]
    assert waiting(again) and creations(again) == [CREATE, CREATE]
    assert s["entered-2"]["save"] == AUTO and s["entered-2"]["users"] == [] and creations(s["entered-2"]) == [CREATE, CREATE]


def test_the_account_switched_away_and_back_keeps_its_creation_request_until_reconciled(browser_results):
    result = scenario(browser_results, "spaces_greeting_creation_return")
    s = creation_steps(result)
    draft = "Draft kept for this account"
    assert result["replacements"] == []
    assert waiting(s["pending"]) and s["pending"]["draft"] == draft
    withheld = s["withheld"]
    assert not withheld["barShown"] and withheld["users"] == [] and withheld["draft"] == ""
    returned = s["returned"]
    assert returned["barTitle"] == "Plan" and returned["users"] == ["Plan question"] and returned["draft"] == draft
    assert returned["save"] == SAVED_NOW and not returned["sendDisabled"] and not returned["newDisabled"]
    assert creations(returned) == [CREATE]
    # The first request has not ended: neither control makes another; the Space's list says it is being created.
    refused = s["refused-while-outstanding"]
    assert refused["spacesOpen"] and refused["status"] == CREATING and refused["titleField"] == "Another"
    assert creations(refused) == [CREATE] and refused["requests"][-1] == LIST_READ
    # Its answer arrived after the account's content was withheld: never read, so uncertain; never opened.
    first = s["first-answered"]
    assert first["status"] == CREATE_UNCERTAIN and first["tone"] == "problem" and first["barTitle"] == "Plan"
    assert creations(first) == [CREATE] and message_posts(first) == [] and first["draft"] == draft
    # New conversation now reads the list again (no creation): it shows what the server holds.
    reconciled = s["reconciled"]
    assert creations(reconciled) == [CREATE] and reconciled["requests"][-2:] == [LIST_READ, LIST_READ]
    assert reconciled["dialogItems"][0] == ["Untitled conversation0 messages", None]
    assert reconciled["status"] == CREATE_UNCERTAIN
    # Then it creates, once, and the draft goes to that conversation.
    assert creations(s["created"]) == [CREATE, CREATE] and s["created"]["save"] == AUTO
    assert message_posts(s["sent"]) == [f"POST {CONVS}/{CONV_NEW2}/messages"] and s["sent"]["users"] == [draft]


def test_a_stalled_creation_is_aborted_said_as_uncertain_and_the_message_stays_with_its_conversation(browser_results):
    s = creation_steps(scenario(browser_results, "spaces_create_timeout"))
    assert waiting(s["pending"]) and s["pending"]["armedTimers"] == 1 and s["pending"]["aborted"] == []
    out = s["timed-out"]
    assert out["aborted"] == [CREATE] and out["armedTimers"] == 0
    assert out["status"] == CREATE_UNCERTAIN and out["tone"] == "problem" and out["spacesOpen"]
    assert out["requests"][-2:] == [CREATE, LIST_READ]             # Read again and shown; never created again.
    assert out["barTitle"] == "Plan" and out["save"] == SAVED_NOW and out["draft"] == "Still for Plan"
    assert not out["sendDisabled"] and not out["newDisabled"] and out["users"] == ["Earlier question"]
    sent = s["sent-to-plan"]
    assert message_posts(sent) == [f"POST {CONVS}/{CONV_A}/messages"] and creations(sent) == [CREATE]
    assert sent["users"] == ["Earlier question", "Still for Plan"]
    assert creations(s["created"]) == [CREATE, CREATE] and s["created"]["users"] == [] and s["created"]["save"] == AUTO


def test_a_creation_confirmed_after_the_wait_is_listed_and_never_opened(browser_results):
    s = creation_steps(scenario(browser_results, "spaces_create_late_after_timeout_1280x800"))
    assert s["timed-out"]["status"] == CREATE_UNCERTAIN and s["timed-out"]["aborted"] == [CREATE]
    late = s["first-late-in-dialog"]
    # Known now: no longer uncertain, listed in the dialog and My Spaces, the conversation on screen unchanged.
    assert late["status"] == "" and late["dialogItems"][0] == ["Untitled conversation", None]
    assert late["side"] == [[NEW_KEY, "Untitled conversation", None], [PLAN_KEY, "Plan", "true"],
                            [BUDGET_KEY, "Budget", None]]
    assert late["barTitle"] == "Plan" and late["draft"] == "Draft through both" and message_posts(late) == []
    assert waiting(s["second-pending"]) and creations(s["second-pending"]) == [CREATE, CREATE]
    entered = s["second-entered"]
    assert entered["side"][:3] == [[NEW2_KEY, "Untitled conversation", "true"], [NEW_KEY, "Untitled conversation", None],
                                   [PLAN_KEY, "Plan", None]]
    assert message_posts(s["sent"]) == [f"POST {CONVS}/{CONV_NEW2}/messages"]
    assert s["sent"]["users"] == ["Draft through both"]


def test_an_older_creations_late_answer_never_ends_a_newer_wait(browser_results):
    s = creation_steps(scenario(browser_results, "spaces_create_older_answer_1280x800"))
    assert waiting(s["second-pending"])
    older = s["older-answered"]
    assert waiting(older) and older["barTitle"] == "Plan" and message_posts(older) == []   # Enter and Send refused.
    assert older["side"][0] == [NEW_KEY, "Untitled conversation", None] and older["draft"] == "Draft for the newer one"
    entered = s["second-entered"]
    assert entered["side"][0] == [NEW2_KEY, "Untitled conversation", "true"] and creations(entered) == [CREATE, CREATE]
    assert message_posts(entered) == [] and entered["draft"] == "Draft for the newer one"


def test_dismissing_the_dialog_ends_the_wait_and_a_late_creation_never_redirects(browser_results):
    s = creation_steps(scenario(browser_results, "spaces_create_dialog_dismissed_1280x800"))
    draft = "Draft for wherever I am"
    pending = s["pending"]
    assert waiting(pending) and pending["spacesOpen"] and pending["status"] == CREATING
    dismissed = s["dismissed"]
    assert not dismissed["spacesOpen"] and dismissed["save"] == SAVED_NOW and dismissed["barTitle"] == "Plan"
    assert not dismissed["sendDisabled"] and not dismissed["newDisabled"] and dismissed["draft"] == draft
    # Its request has not ended: the Space bar's New conversation makes none; the list says it is being created.
    bar = s["bar-refused"]
    assert bar["spacesOpen"] and bar["status"] == CREATING and creations(bar) == [CREATE]
    assert s["budget"]["barTitle"] == "Budget" and s["budget"]["draft"] == draft
    late = s["late-created"]
    assert late["barTitle"] == "Budget" and late["users"] == ["Budget question"] and late["draft"] == draft
    assert late["side"] == [[NEW_KEY, "Dialog title", None], [PLAN_KEY, "Plan", None], [BUDGET_KEY, "Budget", "true"]]
    sent = s["sent-to-budget"]
    assert message_posts(sent) == [f"POST {CONVS}/{CONV_B}/messages"] and sent["users"] == ["Budget question", draft]


def test_escape_on_the_dialog_ends_the_wait_like_close(browser_results):
    s = creation_steps(scenario(browser_results, "spaces_create_dialog_escape"))
    escaped = s["escaped"]
    assert not escaped["spacesOpen"] and escaped["save"] == SAVED_NOW and not escaped["sendDisabled"]
    assert s["late-created"]["barTitle"] == "Plan" and s["late-created"]["users"] == ["Earlier question"]
    assert message_posts(s["sent-to-plan"]) == [f"POST {CONVS}/{CONV_A}/messages"]


def test_an_exception_while_the_outcome_is_shown_ends_the_wait_and_is_reconciled(browser_results):
    s = creation_steps(scenario(browser_results, "spaces_create_exception_in_answer"))
    thrown = s["thrown"]
    assert not thrown["newDisabled"] and not thrown["sendDisabled"] and thrown["save"] == SAVED_NOW
    assert not thrown["spacesOpen"] and thrown["draft"] == "Kept draft" and creations(thrown) == [CREATE]
    reconciled = s["reconciled"]
    assert reconciled["spacesOpen"] and reconciled["status"] == CREATE_UNCERTAIN and creations(reconciled) == [CREATE]
    assert reconciled["requests"][-1] == LIST_READ
    assert creations(s["created"]) == [CREATE, CREATE] and s["created"]["users"] == []


REFUSAL_CONTRACT = [("404-not_found", CREATE_FAILED), ("404-html", CREATE_UNCERTAIN), ("409-limit", CREATE_FAILED),
                    ("409-other", CREATE_UNCERTAIN), ("403-origin", CREATE_FAILED), ("413-body", CREATE_FAILED),
                    ("422-invalid", CREATE_FAILED), ("400-query", CREATE_UNCERTAIN), ("408", CREATE_UNCERTAIN),
                    ("429", CREATE_UNCERTAIN), ("499", CREATE_UNCERTAIN), ("422-no-code", CREATE_UNCERTAIN)]


def test_only_the_servers_own_refusals_before_writing_are_confirmed(browser_results):
    s = creation_steps(scenario(browser_results, "spaces_create_refusal_contract"))
    for index, (label, said) in enumerate(REFUSAL_CONTRACT):
        state = s[label]
        assert state["status"] == said and state["tone"] == "problem", label
        assert state["barTitle"] == "Plan" and state["save"] == SAVED_NOW and state["draft"] == "Kept draft", label
        assert creations(state) == [CREATE] * (index + 1), label           # One request each, never retried.
        assert state["requests"][-2:] == [CREATE, LIST_READ], label


def test_the_creation_lifecycle_is_bounded_owned_by_its_account_and_token_checked():
    source = APP_JS.read_text(encoding="utf-8")
    block = source[source.index("var CREATE_TIMEOUT_MS"):source.index("function setTransitionBusy")]
    assert "var CREATE_TIMEOUT_MS = 25000;" in block
    # Exactly the refusals the server makes before it writes (kalillac_spaces/router.py and its guards).
    table = block[block.index("var CREATE_REFUSALS = {"):block.index("};", block.index("var CREATE_REFUSALS = {"))]
    assert re.findall(r"(\d{3}): \[([^\]]*)\]", table) == [
        ("401", '"not_authenticated"'),
        ("403", '"origin_rejected", "email_verification_required", "account_unavailable"'),
        ("404", '"not_found"'), ("409", '"conversation_limit_reached", "account_changed"'),
        ("413", '"body_too_large"'), ("415", '"json_required"'), ("422", '"invalid_request"')]
    # The wait ends in an abort and an uncertain outcome, never a retry.
    timed = block[block.index("function creationTimedOut"):block.index("function createdIn")]
    assert timed.index('settleCreation(op, "uncertain")') < timed.index("op.controller.abort()")
    assert source.count('spacesRequest("POST", spaceUrl(') == 1
    # Every step: whatever it throws, the creation ends; only its own guards are released.
    step = block[block.index("function creationStep"):block.index("function settleCreation")]
    assert "try {" in step and "} catch (e) {" in step and "} finally {" in step
    assert 'if (failed) settleCreation(op, "uncertain");' in step
    assert "if (op.outcome !== null && !op.parked) releaseCreation(op);" in step
    assert "if (!op || creating !== op) return false;" in block
    assert "else if (CREATIONS[op.account] === op) delete CREATIONS[op.account];" in block
    # The account's content withheld: the wait ends, the request is kept.
    withhold = source[source.index("function withholdAccountContent"):source.index("function replacePage")]
    assert "if (creating) abandonCreation(creating);" in withhold and "delete CREATIONS" not in withhold


# --- Targeted Spaces corrections (2026-12-06) -----------------------------------------------------------------------
SPACES_FAILED = "Kalillac couldn't load your Spaces. Please try again."
UNCERTAIN_AND_FAILED = CREATE_UNCERTAIN + " " + SPACES_FAILED
SPACES_READ = "/api/spaces?limit="


def spaces_reads(state):
    return [u for u in state["navRequests"] if u.startswith(SPACES_READ)]


def test_a_creation_merged_into_an_older_first_page_is_counted_once(browser_results):
    """Codex's scenario: 51 conversations, the first 50-row page held, a conversation created, the page released."""
    s = creation_steps(scenario(browser_results, "spaces_create_paginated_count_1280x800"))
    assert s["counted"]["sideCounts"] == [["Research", "51"]]
    held = s["page-held"]
    assert held["sideCounts"] == [["Research", "51"]] and held["side"] == [] and held["barTitle"] == "Plan"
    # Confirmed while the page is still on its way: counted at once (the Spaces list was read before it was sent).
    created = s["created-page-held"]
    assert created["sideCounts"] == [["Research", "52"]] and creations(created) == [CREATE]
    assert created["draft"] == "For the new conversation" and created["users"] == [] and created["save"] == AUTO
    # The older page arrives: the new conversation stays listed and current, and is not counted twice.
    released = s["page-released"]
    assert released["sideCounts"] == [["Research", "52"]]
    assert len(released["side"]) == 51
    assert released["side"][0] == [NEW_KEY, "Untitled conversation", "true"]
    assert released["side"][1] == [PLAN_KEY, "Plan", None]
    assert creations(released) == [CREATE]
    sent = s["sent"]
    assert message_posts(sent) == [f"POST {CONVS}/{CONV_NEW}/messages"] and sent["users"] == ["For the new conversation"]
    # The server's own count, read after the creation, includes it: still 52.
    again = s["read-again"]
    assert again["sideCounts"] == [["Research", "52"]] and again["side"][0] == [NEW_KEY, "Untitled conversation", "true"]
    assert len(spaces_reads(again)) > len(spaces_reads(sent))


def test_a_count_read_while_the_creation_was_pending_is_read_again_never_added_to(browser_results):
    s = creation_steps(scenario(browser_results, "spaces_create_count_overlap_1280x800"))
    assert waiting(s["pending"]) and s["pending"]["sideCounts"] == [["Research", "51"]]
    overlap = s["overlap-answered"]
    assert waiting(overlap) and overlap["sideCounts"] == [["Research", "52"]]     # The server's count, as read.
    confirmed = s["confirmed"]
    # It may or may not have included the creation (here it did): read again, never 53.
    assert confirmed["sideCounts"] == [["Research", "52"]]
    assert len(spaces_reads(confirmed)) == len(spaces_reads(overlap)) + 1
    assert confirmed["side"][0] == [NEW_KEY, "Untitled conversation", "true"]
    assert [row[0] for row in confirmed["side"]].count(NEW_KEY) == 1
    assert creations(confirmed) == [CREATE] and confirmed["draft"] == "Overlapping draft"


def test_an_uncertain_creation_stays_said_when_its_list_cannot_be_read(browser_results):
    s = creation_steps(scenario(browser_results, "spaces_create_uncertain_list_fails"))
    draft = "Kept for Plan"
    for label in ("http-failed", "rejected"):
        state = s[label]
        # The creation's warning beside the list's failure, marked as a problem, with Try again for the list only.
        assert state["spacesOpen"] and state["dialogTitle"] == "Research", label
        assert state["status"] == UNCERTAIN_AND_FAILED and state["tone"] == "problem", label
        assert state["retry"] == [["Try again", "spaces-status", "button", False]], label
        assert state["dialogItems"] == [], label
        # Nothing created again; the draft and Plan are kept; nothing sent.
        assert creations(state) == [CREATE] and state["requests"][-1] == LIST_READ, label
        assert state["barTitle"] == "Plan" and state["draft"] == draft and state["users"] == ["Earlier question"], label
        assert message_posts(state) == [] and not state["sendDisabled"], label
    assert s["http-failed"]["requests"][-2:] == [CREATE, LIST_READ]
    # New conversation again while unreconciled: no creation, the list is read again (that request rejected).
    assert s["rejected"]["requests"][-3:] == [CREATE, LIST_READ, LIST_READ]
    reconciled = s["reconciled"]
    assert reconciled["requests"][-4:] == [CREATE, LIST_READ, LIST_READ, LIST_READ] and creations(reconciled) == [CREATE]
    assert reconciled["retry"] == [] and reconciled["status"] == CREATE_UNCERTAIN and len(reconciled["dialogItems"]) == 1
    assert reconciled["draft"] == draft and reconciled["barTitle"] == "Plan"
    sent = s["sent-to-plan"]
    assert message_posts(sent) == [f"POST {CONVS}/{CONV_A}/messages"] and sent["users"] == ["Earlier question", draft]
    # Reconciled: the next New conversation creates (once).
    assert creations(s["created"]) == [CREATE, CREATE] and s["created"]["users"] == [] and s["created"]["save"] == AUTO


def test_counts_are_derived_and_failed_lists_keep_the_creation_warning():
    source = APP_JS.read_text(encoding="utf-8")
    # No count is raised by hand: a created conversation is counted from CREATED against the read behind the count.
    assert "conversation_count += 1" not in source
    count = source[source.index("function navCount"):source.index("function navCountChanged")]
    assert "if (made.sent > counted.answered) n += 1;" in count
    assert "else if (made.confirmed > counted.asked) unsure = true;" in count and "return unsure ? null : n;" in count
    assert "op.sent = ++countClock;" in source and source.index("op.sent = ++countClock;") < source.index(
        'spacesRequest("POST", spaceUrl(')
    # Every failed read of a Space's list goes through conversationsFailed (the warning kept, Try again for the list).
    show = source[source.index("function showSpace(space)"):source.index("function creationWarningFor")]
    assert show.count("conversationsFailed(view, true)") == 2 and "setSpacesStatus(COPY_SPACES_FAILED)" not in show
    failed = source[source.index("function conversationsFailed"):source.index("function loadMoreConversations")]
    assert "showCreationSpace(view.space)" in failed and 'spacesRequest("POST"' not in failed
    assert 'again.setAttribute("aria-describedby", "spaces-status");' in failed


# --- Targeted deletion count correction (2026-12-06) ----------------------------------------------------------------
EARLIER_1 = "abcdef01-0000-4000-8000-000000000001"
EARLIER_1_KEY = f"c:{SPACE_A}:{EARLIER_1}"
DELETE_EARLIER_1 = f"DELETE {CONVS}/{EARLIER_1}"
DRAFT_KEPT = "Draft kept for Plan"


def side_keys(state):
    return [row[0] for row in state["side"]]


def plan_kept(state):
    """Plan stays the conversation on screen (current in My Spaces), with its draft; nothing was sent."""
    return (state["barTitle"] == "Plan" and state["draft"] == DRAFT_KEPT and state["side"][0] == [PLAN_KEY, "Plan", "true"]
            and message_posts(state) == [])


def test_a_count_read_after_the_deletion_committed_is_not_lowered_again(browser_results):
    """Codex's first finding: the Spaces read includes the committed deletion before the delete's 204 arrives."""
    s = creation_steps(scenario(browser_results, "spaces_delete_count_read_committed_1280x800"))
    pending = s["pending"]
    assert pending["sideCounts"] == [["Research", "51"]] and pending["deleteRequests"] == [DELETE_EARLIER_1]
    committed = s["committed-read"]
    assert committed["sideCounts"] == [["Research", "50"]]           # The server's count, deletion included.
    deleted = s["deleted"]
    # The 204 arrives: that count may or may not have included it (here it did), so it is hidden and read again.
    assert deleted["sideCounts"] == [["Research", None]], deleted["sideCounts"]
    assert len(spaces_reads(deleted)) == len(spaces_reads(committed)) + 1
    assert deleted["rows"].count("Earlier 1") == 0 and len(deleted["rows"]) == 49 and plan_kept(deleted)
    for label in ("reread", "relisted", "next-page"):
        state = s[label]
        assert state["sideCounts"] == [["Research", "50"]], (label, state["sideCounts"])
        assert EARLIER_1_KEY not in side_keys(state) and plan_kept(state), label
        assert state["deleteRequests"] == [DELETE_EARLIER_1], label         # Never sent again.
    assert len(s["relisted"]["side"]) == 50
    # The dialog's next page follows its earlier first page: 50 listed, Earlier 1 not among them, Earlier 50 last.
    page = s["next-page"]
    assert len(page["rows"]) == 50 and "Earlier 1" not in page["rows"] and page["rows"][-1] == "Earlier 50"


def test_a_count_read_before_the_deletion_and_answered_after_it_never_restores_it(browser_results):
    """Codex's second finding: a Spaces read captures the pre-deletion total but arrives after the delete's 204."""
    s = creation_steps(scenario(browser_results, "spaces_delete_count_read_stale_1280x800"))
    assert s["reads-pending"]["sideCounts"] == [["Research", "51"]]
    deleted = s["deleted"]
    # The count read before the deletion was sent cannot include it: one less, at once.
    assert deleted["sideCounts"] == [["Research", "50"]] and deleted["deleteRequests"] == [DELETE_EARLIER_1]
    stale = s["stale-answered"]
    # A read that overlapped the deletion may or may not include it: it is not applied but read again; the count
    # stays the one derived from the read before the deletion (50), never that read's old 51.
    assert stale["sideCounts"] == [["Research", "50"]], stale["sideCounts"]
    assert len(spaces_reads(stale)) == len(spaces_reads(deleted)) + 1
    for label in ("reread", "stale-page"):
        state = s[label]
        assert state["sideCounts"] == [["Research", "50"]], (label, state["sideCounts"])
        assert EARLIER_1_KEY not in side_keys(state) and plan_kept(state), label
        assert state["deleteRequests"] == [DELETE_EARLIER_1], label
    # A page of the Space read before the deletion still lists it: it stays out (49 of that page's 50 rows).
    page = s["stale-page"]
    assert len(page["side"]) == 49 and "Earlier 1" not in page["rows"] and len(page["rows"]) == 49


def test_a_conversation_created_and_deleted_around_one_count_read_is_counted_once_each_way(browser_results):
    s = creation_steps(scenario(browser_results, "spaces_create_delete_count_overlap_1280x800"))
    created = s["created"]
    assert created["sideCounts"] == [["Research", "52"]] and created["side"][0] == [NEW_KEY, "Untitled conversation", "true"]
    deleted = s["deleted"]
    # Added once, taken away once: 51; the deleted conversation was on screen, so it is left.
    assert deleted["sideCounts"] == [["Research", "51"]], deleted["sideCounts"]
    assert NEW_KEY not in side_keys(deleted) and not deleted["barShown"]
    assert deleted["deleteRequests"] == [f"DELETE {CONVS}/{CONV_NEW}"] and creations(deleted) == [CREATE]
    span = s["span-answered"]
    # The read asked before both and answered after both: not applied but read again, never its 52.
    assert span["sideCounts"] == [["Research", "51"]], span["sideCounts"]
    assert len(spaces_reads(span)) == len(spaces_reads(deleted)) + 1
    final = s["final"]
    assert final["sideCounts"] == [["Research", "51"]], final["sideCounts"]
    assert NEW_KEY not in side_keys(final) and creations(final) == [CREATE]
    assert final["deleteRequests"] == [f"DELETE {CONVS}/{CONV_NEW}"]


def test_a_deletion_of_unknown_outcome_hides_the_count_until_read_again_and_is_never_resent(browser_results):
    s = creation_steps(scenario(browser_results, "spaces_delete_count_unknown_outcome_1280x800"))
    failed = s["failed"]
    assert failed["sideCounts"] == [["Research", None]], failed["sideCounts"]
    assert failed["asking"] and failed["deleteRequests"] == [DELETE_EARLIER_1]
    assert "Earlier 1" in failed["rows"] and len(failed["rows"]) == 50 and plan_kept(failed)
    again = s["reread"]
    assert again["sideCounts"] == [["Research", "50"]], again["sideCounts"]
    assert EARLIER_1_KEY not in side_keys(again) and plan_kept(again)
    assert again["deleteRequests"] == [DELETE_EARLIER_1]


def test_deletions_are_counted_through_the_same_reconciliation_as_creations():
    source = APP_JS.read_text(encoding="utf-8")
    # No count is lowered (or raised) by hand: deletions are derived in navCount from DELETED, like creations.
    assert "conversation_count -=" not in source and "conversation_count += 1" not in source
    count = source[source.index("function navCount"):source.index("function navCountChanged")]
    assert "if (gone.deleted && gone.sent > counted.answered) n -= 1;" in count
    assert "gone.ended < counted.asked) return;" in count and "else unsure = true;" in count
    remove = source[source.index("function navRemoveConversation"):source.index("function navEnter")]
    assert "conversation_count" not in remove and "CREATED" not in remove
    # The deletion's place on the clock is taken before its request; it is sent once, never retried.
    delete = source[source.index("function confirmDeleteConversation"):source.index("function readSpace")]
    assert delete.index("noteDeleting(view.space.id, c.id)") < delete.index('spacesRequest("DELETE"')
    assert delete.count('spacesRequest("DELETE"') == 1 and delete.count("deletionEnded(gone,") == 2
    # Pages read before a deletion leave the deleted conversation out; an overlapping read is read again.
    read = source[source.index("function readConversations"):source.index("function showSpace(space)")]
    assert "wasDeleted(c.id)" in read
    assert "var endedSince = DELETED.some(function (gone) { return gone.ended > countAsked; });" in source


# --- Conversation state reconciliation (2026-12-06) -----------------------------------------------------------------
DELETE_UNCERTAIN = "Kalillac couldn't confirm that the conversation was deleted."
CHECK_EARLIER_1 = f"GET {CONVS}/{EARLIER_1}?limit=1"
PLAN_MESSAGES = f"{CONVS}/{CONV_A}/messages"
RETRY = [["Try again", "spaces-status", "button", False]]
CONFIRM_NOTE = "Couldn’t confirm a deletion. Try again"


def recon_steps(name, browser_results):
    return {s_["label"]: s_ for s_ in scenario(browser_results, name)["steps"] if "checks" in s_}


def test_an_uncertain_deletion_hides_every_count_until_its_conversation_is_read(browser_results):
    """Codex's first finding: a deletion of unknown outcome in a Space whose whole list is loaded."""
    s = recon_steps("spaces_delete_uncertain_full_list_1280x800", browser_results)
    assert s["listed"]["sideCounts"] == [["Research", "3"]] and len(s["listed"]["side"]) == 3
    for label, state in s.items():
        assert state["deleteRequests"] == ([] if label == "listed" else [f"DELETE {CONVS}/{EARLIER_1}"]), label
        if label != "sent":
            assert plan_kept(state), label
    uncertain = s["uncertain"]
    # Not known whether it was made: no count (not even the whole list's length); its conversation is read.
    assert uncertain["sideCounts"] == [["Research", None]], uncertain["sideCounts"]
    assert uncertain["askError"] == DELETE_UNCERTAIN and uncertain["checks"] == [CHECK_EARLIER_1]
    assert uncertain["status"] == DELETE_UNCERTAIN and uncertain["tone"] == "problem"
    assert uncertain["dialogRetry"] == [] and "Earlier 1" in uncertain["rows"]
    # An older list that still holds it is shown, but restores no count.
    old = s["old-list"]
    assert old["sideCounts"] == [["Research", None]], old["sideCounts"]
    assert EARLIER_1_KEY in side_keys(old)
    # Its read fails: still unknown, said with Try again in the dialog and in My Spaces; nothing is sent again.
    failed = s["check-failed"]
    assert failed["sideCounts"] == [["Research", None]] and failed["status"] == DELETE_UNCERTAIN
    assert failed["dialogRetry"] == RETRY and CONFIRM_NOTE in failed["sideNotes"]
    assert ["Try again", f"d:{SPACE_A}", "button"] in failed["sideRetries"]
    # Another Space: nothing of it is said there; Research's count stays hidden.
    other = s["other-space"]
    assert other["dialogTitle"] == "Notes" and other["status"] != DELETE_UNCERTAIN and other["dialogRetry"] == []
    assert other["sideCounts"] == [["Research", None]]
    # Back in Research: its list and its conversation are read again (failing again): Try again once more.
    assert s["rechecking"]["status"] == DELETE_UNCERTAIN and s["rechecking"]["dialogRetry"] == []
    assert s["rechecking"]["checks"] == [CHECK_EARLIER_1] * 2
    assert s["check-failed-2"]["dialogRetry"] == RETRY and s["check-failed-2"]["sideCounts"] == [["Research", None]]
    retried = s["retried"]
    assert retried["rows"] == ["Plan", "Budget"] and retried["checks"] == [CHECK_EARLIER_1] * 3
    assert retried["sideCounts"] == [["Research", None]]
    # Not found: it was deleted. Counted once (2); out of both lists; said.
    resolved = s["resolved"]
    assert resolved["sideCounts"] == [["Research", "2"]], resolved["sideCounts"]
    assert EARLIER_1_KEY not in side_keys(resolved) and resolved["status"] == "Conversation deleted."
    assert resolved["dialogRetry"] == [] and CONFIRM_NOTE not in resolved["sideNotes"]
    # A list read before that, answered after it, never brings it back.
    late = s["old-list-2"]
    assert late["sideCounts"] == [["Research", "2"]] and side_keys(late) == [PLAN_KEY, BUDGET_KEY]
    sent = s["sent"]
    assert sent["messagePosts"] == [PLAN_MESSAGES] and sent["users"] == ["Plan question", DRAFT_KEPT]


def test_a_late_creation_answer_never_reactivates_a_conversation_deleted_since(browser_results):
    """Codex's second finding: a held 201, the conversation found by a list and deleted, then the 201 released."""
    s = recon_steps("spaces_create_late_after_deleted_1280x800", browser_results)
    assert s["creating"]["sideCounts"] == [["Research", "51"]] and s["creating"]["newDisabled"]
    found = s["found"]
    assert found["rows"][0] == "Untitled conversation" and len(found["rows"]) == 50
    deleted = s["deleted"]
    # The deletion may be of the conversation the creation makes: its count waits for the creation's answer.
    assert deleted["sideCounts"] == [["Research", None]], deleted["sideCounts"]
    assert deleted["deleteRequests"] == [f"DELETE {CONVS}/{CONV_NEW}"] and "Untitled conversation" not in deleted["rows"]
    late = s["late-created"]
    # Never opened, listed, chosen or counted again; Plan, its draft and its sends stay; the guard is released.
    assert plan_kept(late) and late["barTitle"] == "Plan" and not late["newDisabled"]
    assert NEW_KEY not in side_keys(late) and "Untitled conversation" not in late["rows"]
    assert late["sideCounts"] == [["Research", "51"]], late["sideCounts"]
    assert creations(late) == [CREATE]
    sent = s["sent"]
    assert sent["messagePosts"] == [PLAN_MESSAGES] and sent["users"] == ["Plan question", DRAFT_KEPT]
    again = s["created-again"]
    assert creations(again) == [CREATE, CREATE] and again["side"][0] == [NEW2_KEY, "Untitled conversation", "true"]
    assert NEW_KEY not in side_keys(again) and again["sideCounts"] == [["Research", "52"]]


def test_a_deletion_is_never_taken_from_a_count_read_while_the_creation_was_pending(browser_results):
    """SP-2 run 48150818658: My Spaces' own Spaces read is answered after the creation was sent (the server's count
    before it), the conversation is found by a list and deleted, then the 201 is released. The read may or may not
    have counted the conversation the deletion removed: 51 less one is never shown."""
    s = recon_steps("spaces_create_late_after_deleted_read_overlap_1280x800", browser_results)
    creating = s["creating"]
    assert creating["sideCounts"] == [["Research", "51"]] and creating["newDisabled"]
    overlap = s["overlap-answered"]
    # The held read was asked before the creation was sent and is answered now: its count, as the server gave it.
    assert len(spaces_reads(overlap)) == len(spaces_reads(creating)) and creations(overlap) == [CREATE]
    assert overlap["sideCounts"] == [["Research", "51"]] and overlap["newDisabled"]
    found = s["found"]
    assert found["rows"][0] == "Untitled conversation" and len(found["rows"]) == 50
    assert found["sideCounts"] == [["Research", "51"]]
    deleted = s["deleted"]
    # The deletion may be of the conversation the creation makes: its count waits for the creation's answer.
    assert deleted["sideCounts"] == [["Research", None]], deleted["sideCounts"]
    assert deleted["deleteRequests"] == [f"DELETE {CONVS}/{CONV_NEW}"] and "Untitled conversation" not in deleted["rows"]
    # Waiting, not asking: nothing is read again until the creation's answer.
    assert len(spaces_reads(deleted)) == len(spaces_reads(overlap))
    late = s["late-created"]
    # The creation's answer: the count is read again (the read overlapped it), and is the server's 51.
    assert len(spaces_reads(late)) == len(spaces_reads(deleted)) + 1
    assert late["sideCounts"] == [["Research", "51"]], late["sideCounts"]
    assert plan_kept(late) and late["barTitle"] == "Plan" and not late["newDisabled"]
    assert NEW_KEY not in side_keys(late) and "Untitled conversation" not in late["rows"]
    assert creations(late) == [CREATE] and late["deleteRequests"] == [f"DELETE {CONVS}/{CONV_NEW}"]


def test_a_late_open_answer_never_opens_a_conversation_deleted_since(browser_results):
    s = recon_steps("spaces_open_late_after_deleted_1280x800", browser_results)
    for label in ("deleted", "late-open"):
        state = s[label]
        assert plan_kept(state) and EARLIER_1_KEY not in side_keys(state), label
        assert "Earlier 1" not in state["rows"] and state["deleteRequests"] == [f"DELETE {CONVS}/{EARLIER_1}"], label
    assert s["late-open"]["status"] == "Conversation deleted."
    assert s["late-open"]["sideCounts"] == [["Research", "50"]]
    assert s["sent"]["messagePosts"] == [PLAN_MESSAGES] and s["sent"]["users"] == ["Plan question", DRAFT_KEPT]
    assert s["sent"]["sideCounts"] == [["Research", "50"]]


def test_an_uncertain_deletion_deleted_again_is_counted_once_through_an_account_check(browser_results):
    s = recon_steps("spaces_delete_uncertain_reconfirm_once_1280x800", browser_results)
    uncertain = s["uncertain"]
    assert uncertain["sideCounts"] == [["Research", None]] and uncertain["askError"] == DELETE_UNCERTAIN
    assert uncertain["checks"] == [CHECK_EARLIER_1] and uncertain["deleteRequests"] == [f"DELETE {CONVS}/{EARLIER_1}"]
    # Deleted again by the customer (never automatically): confirmed, and counted once.
    for label in ("confirmed", "reconfirmed", "checked"):
        state = s[label]
        assert state["sideCounts"] == [["Research", "50"]], (label, state["sideCounts"])
        assert state["deleteRequests"] == [f"DELETE {CONVS}/{EARLIER_1}"] * 2, label
        assert EARLIER_1_KEY not in side_keys(state) and plan_kept(state), label
    assert s["sent"]["messagePosts"] == [PLAN_MESSAGES] and s["sent"]["users"] == ["Plan question", DRAFT_KEPT]


def test_one_reconciliation_settles_deletions_and_late_answers():
    source = APP_JS.read_text(encoding="utf-8")
    count = source[source.index("function navCount"):source.index("function navCountChanged")]
    assert count.index("if (deletionUnknownIn(space.id)) return null;") < count.index("return entry.list.length;")
    recon = source[source.index("function reconcileDeletion"):source.index("function reconcileDeletionsIn")]
    assert 'spacesRequest("GET", spaceUrl(gone.spaceId, "/conversations/" + gone.id + "?limit=1"), undefined, "low")' in recon
    assert '"DELETE"' not in recon and "if (gone.checking !== check" in recon
    delete = source[source.index("function confirmDeleteConversation"):source.index("function readSpace")]
    assert delete.count('spacesRequest("DELETE"') == 1
    present = source[source.index("function presentCreation"):source.index("function creationRefusedFor")]
    assert present.index('if (outcome === "created" && deletionAsked(conversation.id)) return;') < present.index(
        "enterSpace(op.space, conversation")
    opening = source[source.index("function openSpaceConversation"):source.index("var spacesReturnFocus")]
    assert opening.index("if (deletionAsked(conversation.id)) return;") < opening.index("enterSpace(space, conversation, r.data")
    late = source[source.index("function createdLate"):source.index("function presentCreation")]
    assert late.index("if (deletionAsked(conversation.id)) return;") < late.index("navCreated(op.space, conversation)")
    assert "deletionAsked(made.id)" in source[source.index("function withCreated"):source.index("function showCreationSpace")]
    withhold = source[source.index("function withholdAccountContent"):source.index("function replacePage")]
    assert "CREATED = [];" in withhold and "DELETED = [];" in withhold


# --- Active conversation deletion safety (2026-12-06) ---------------------------------------------------------------
DELETE_PLAN = [f"DELETE {CONVS}/{CONV_A}"]
GONE_SAID = "This conversation was deleted. Anything you hadn’t sent is still in the message box."


def active_steps(name, browser_results):
    return {s_["label"]: s_ for s_ in scenario(browser_results, name)["steps"] if "navStatus" in s_}


def left_with_draft(state, draft):
    """Out of the deleted conversation: no Space bar, nothing of Plan in My Spaces, the draft in the box (unsent), the
    change said beside the message box, and Send available (with a draft) for what is now on screen."""
    return (not state["barShown"] and state["draft"] == draft and PLAN_KEY not in side_keys(state)
            and state["notice"] == GONE_SAID and state["sendDisabled"] == (draft.strip() == ""))


def never_sent_to_plan_after(state, before):
    return state["messagePosts"] == [PLAN_MESSAGES] * before


def test_an_open_conversation_deleted_during_an_account_check_is_left_once_the_account_is_confirmed(browser_results):
    s = active_steps("spaces_delete_active_during_check_1280x800", browser_results)
    assert s["covered"]["covered"] == "pending" and s["covered"]["deleteRequests"] == DELETE_PLAN
    held = s["deleted-while-covered"]
    assert held["covered"] == "pending" and held["messagePosts"] == [] and held["chatPosts"] == 0
    back = s["reconfirmed"]
    assert back["covered"] is None and left_with_draft(back, DRAFT_KEPT), {k: back[k] for k in (
        "barShown", "barTitle", "draft", "notice", "sendDisabled")}
    sent = s["sent"]
    assert sent["messagePosts"] == [] and sent["chatPosts"] == 1 and sent["users"] == [DRAFT_KEPT]
    assert sent["deleteRequests"] == DELETE_PLAN and sent["notice"] is None


def test_an_open_conversation_deleted_after_an_account_check_is_left_at_once(browser_results):
    s = active_steps("spaces_delete_active_after_check_1280x800", browser_results)
    assert s["reconfirmed"]["barTitle"] == "Plan" and s["reconfirmed"]["draft"] == DRAFT_KEPT
    deleted = s["deleted"]
    assert left_with_draft(deleted, DRAFT_KEPT), {k: deleted[k] for k in ("barShown", "draft", "notice", "sendDisabled")}
    assert s["sent"]["messagePosts"] == [] and s["sent"]["chatPosts"] == 1


def test_an_open_conversation_deleted_while_withheld_is_never_entered_again(browser_results):
    s = active_steps("spaces_delete_active_while_withheld_1280x800", browser_results)
    assert s["withheld"]["accountCheck"] and not s["withheld"]["barShown"]
    returned = s["returned"]
    # Read again for the same account (a read answered before the deletion committed): never entered.
    assert not returned["barShown"] and returned["draft"] == DRAFT_KEPT, (returned["barShown"], returned["draft"])
    assert returned["messagePosts"] == [] and not returned["sendDisabled"] and returned["notice"] == GONE_SAID
    assert s["sent"]["messagePosts"] == [] and s["sent"]["chatPosts"] == 1 and s["sent"]["users"] == [DRAFT_KEPT]


def test_an_open_conversation_deleted_while_a_message_is_answered_is_left_when_it_ends(browser_results):
    s = active_steps("spaces_delete_active_while_sending_1280x800", browser_results)
    assert s["sending"]["messagePosts"] == [PLAN_MESSAGES] and s["sending"]["users"] == ["Plan question", DRAFT_KEPT]
    during = s["deleted-while-sending"]
    # Never interrupted: the request goes on (not aborted), the conversation stays until it ends.
    assert during["barTitle"] == "Plan" and during["aborted"] == [] and during["save"][0] == "working"
    answered = s["answered"]
    assert answered["save"][0] != "saved", answered["save"]
    assert left_with_draft(answered, ""), {k: answered[k] for k in ("barShown", "draft", "notice", "save", "sendDisabled")}
    assert answered["aborted"] == [] and never_sent_to_plan_after(answered, 1)
    sent = s["sent"]
    assert never_sent_to_plan_after(sent, 1) and sent["chatPosts"] == 1 and sent["users"] == ["Next message"]


def test_an_open_conversation_deleted_after_its_message_was_answered_is_left_at_once(browser_results):
    s = active_steps("spaces_delete_active_after_sending_1280x800", browser_results)
    assert s["answered"]["save"][0] == "saved" and s["answered"]["barTitle"] == "Plan"
    deleted = s["deleted"]
    assert left_with_draft(deleted, ""), {k: deleted[k] for k in ("barShown", "draft", "notice", "sendDisabled")}
    assert deleted["save"][0] != "saved"
    sent = s["sent"]
    assert never_sent_to_plan_after(sent, 1) and sent["chatPosts"] == 1


def test_a_late_answer_for_a_deleted_conversation_never_says_saved_while_it_cannot_be_left(browser_results):
    s = active_steps("spaces_delete_active_sending_and_check_1280x800", browser_results)
    covered = s["answered-while-covered"]
    assert covered["covered"] == "pending" and covered["save"][0] != "saved", covered["save"]
    assert covered["aborted"] == []
    back = s["reconfirmed"]
    assert left_with_draft(back, ""), {k: back[k] for k in ("barShown", "draft", "notice", "save", "sendDisabled")}
    sent = s["sent"]
    assert never_sent_to_plan_after(sent, 1) and sent["chatPosts"] == 1


def test_another_conversation_deleted_while_a_message_is_answered_leaves_the_open_one_alone(browser_results):
    s = active_steps("spaces_delete_active_other_while_sending_1280x800", browser_results)
    answered = s["answered"]
    assert answered["barTitle"] == "Plan" and answered["save"][0] == "saved" and answered["notice"] is None
    assert answered["side"][0] == [PLAN_KEY, "Plan", "true"] and EARLIER_1_KEY not in side_keys(answered)
    sent = s["sent"]
    assert sent["messagePosts"] == [PLAN_MESSAGES] * 2 and sent["chatPosts"] == 0


def test_a_deleted_conversation_is_refused_at_the_submission_boundary():
    source = APP_JS.read_text(encoding="utf-8")
    start = source.index("function requestReply")
    reply = source[start:source.index("exchange.epoch = conversationEpoch;", start)]
    assert reply.index("if (spaceDestinationGone()) return Promise.resolve();") < reply.index("requestSpaceReply(exchange)")
    send = source[source.index("function sendText"):source.index("function retryExchange")]
    assert send.index("if (spaceDestinationGone())") < send.index('input.value = ""')
    for name, end in (("function retryExchange", "function retryTurn"), ("function retryTurn", "function startNewConversation")):
        assert "if (spaceDestinationGone()) { leaveGoneConversation(); return; }" in source[source.index(name):source.index(end)]
    space = source[source.index("function requestSpaceReply"):source.index("var spacesSide = ")]
    assert space.count("leaveGoneConversation();") == 1
    save = source[source.index("function setSaveState"):source.index("function exchangeStored")]
    assert 'if (state !== "auto" && spaceDestinationGone()) return;' in save
    sync = source[source.index("function syncSendEnabled"):source.index("function syncSendEnabled") + 900]
    assert "if (spaceDestinationGone()) actionBtn.disabled = true;" in sync
    gone = source[source.index("var GONE = [];"):source.index("function reconcileDeletion")]
    assert "g.owner === accountOwner" in gone
    withhold = source[source.index("function withholdAccountContent"):source.index("function replacePage")]
    assert "GONE" not in withhold
    uncover = source[source.index("function uncoverAccountContent"):source.index("function accountWithheld")]
    assert "leaveGoneConversation();" in uncover
