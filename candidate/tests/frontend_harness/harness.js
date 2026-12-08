/* Executable harness for the chat frontend's error contract.

   Loaded by test_frontend_error_contract.py into the real frontend/index.html,
   before any other script, so it can replace window.fetch before app.js runs.
   It drives the page only through its real DOM controls and events, never
   through app.js internals, and records what the page shows and what it
   would have sent.

   Two modes:
   - /app/?scenario=<name>: run one scenario against the real app.
   - /__harness__/runner?scenarios=a,b,...: run each scenario in a fresh
     same-origin iframe and write every result, as JSON, into <pre id="results">.
     The runner is each scenario's parent window, so it also records every
     message the framed chat posts to its parent -- which must be none: the
     chat never messages the page that embeds it.

   No request leaves the page: fetch is replaced before app.js loads. */
(function () {
  "use strict";

  function wait(ms) {
    return new Promise(function (resolve) { setTimeout(resolve, ms); });
  }

  // ---- runner page -----------------------------------------------------------
  if (location.pathname.indexOf("/__harness__/runner") === 0) {
    var names = (new URLSearchParams(location.search).get("scenarios") || "")
      .split(",").filter(Boolean);

    var runAll = function () {
      var results = {};
      var chain = Promise.resolve();

      names.forEach(function (name) {
        chain = chain.then(function () {
          return new Promise(function (resolve) {
            var frame = document.createElement("iframe");
            var messages = [];
            var onMessage = function (event) {
              if (event.source !== frame.contentWindow) return;
              messages.push({ origin: event.origin, data: event.data });
            };
            window.addEventListener("message", onMessage);
            frame.setAttribute("allow", "clipboard-write");
            // A phone-sized (or other named) viewport for the scenario that measures layout.
            var size = /_(\d{3,4})x(\d{3,4})$/.exec(name);
            if (size) {
              frame.style.border = "0";
              frame.style.width = size[1] + "px";
              frame.style.height = size[2] + "px";
            }
            frame.src = "/app/?scenario=" + encodeURIComponent(name);
            document.body.appendChild(frame);
            var waited = 0;

            (function poll() {
              var win = frame.contentWindow;
              var done = win && win.__HARNESS_RESULT__;

              // Virtual time: a scenario that waits through the reasoning-modes retries needs more than 20 s.
              if (done || waited >= 40000) {
                window.removeEventListener("message", onMessage);
                results[name] = done || { error: "timeout" };
                results[name].parentMessages = messages;
                results[name].runnerOrigin = location.origin;
                frame.parentNode.removeChild(frame);
                resolve();
                return;
              }

              waited += 25;
              setTimeout(poll, 25);
            })();
          });
        });
      });

      chain.then(function () {
        document.getElementById("results").textContent = JSON.stringify(results);
      });
    };

    window.addEventListener("load", runAll);
    return;
  }

  // ---- scenario page: scripted fetch ------------------------------------------
  var scenarioName = new URLSearchParams(location.search).get("scenario") || "";
  var queue = [];
  var requests = [];
  var deferred = {};

  // Reasoning scenarios: the page is marked as a reasoning-modes deployment before app.js runs.
  if (scenarioName.indexOf("reasoning_") === 0 || scenarioName === "spaces_with_modes") {
    document.documentElement.setAttribute("data-kalillac-reasoning", "on");
  }
  if (scenarioName === "reasoning_learn_more_accounts" || scenarioName === "reasoning_unoffered" ||
      scenarioName === "reasoning_anonymous" || scenarioName.indexOf("reasoning_preferences") === 0) {
    document.documentElement.setAttribute("data-kalillac-accounts", "on");
  }

  // Phase 4C.3 acceptance correction: the account's default reasoning in Spaces' new conversations.
  if (scenarioName.indexOf("reasoning_preferences_space") === 0) {
    document.documentElement.setAttribute("data-kalillac-spaces", "on");
    queue.push({ status: 200, json: { spaces: [], next_cursor: null } });
  }

  // Accounts scenarios: the page is marked as an accounts deployment before app.js runs.
  if (scenarioName.indexOf("accounts_") === 0) {
    document.documentElement.setAttribute("data-kalillac-accounts", "on");
  }

  // Spaces scenarios: the page is marked as a Spaces deployment before app.js runs, and the one
  // question app.js then asks (may this account use Spaces?) is answered first.
  if (scenarioName.indexOf("spaces_files_") === 0) {
    // Phase 4B corrections: also a files deployment, a Premium account; app.js asks about files first.
    document.documentElement.setAttribute("data-kalillac-files", "on");
    queue.push({ status: 200, json: { files: [], can_add: true } });
  }
  if (scenarioName.indexOf("spaces_") === 0) {
    document.documentElement.setAttribute("data-kalillac-spaces", "on");
    queue.push(scenarioName === "spaces_not_offered" || scenarioName === "spaces_signed_out_accounts"
      ? { status: 401, json: { error: "not_authenticated" } }
      : { status: 200, json: { spaces: [], next_cursor: null } });
  }

  // Customer navigation: a signed-in account on an accounts and Spaces deployment, and pages opened with a
  // Space and conversation (or ?spaces=open) in the address, as the account pages link back.
  var ADDRESSES = {
    spaces_restore_from_address: "&space=11111111-1111-4111-8111-111111111111&conversation=33333333-3333-4333-8333-333333333333",
    spaces_restore_refused: "&space=11111111-1111-4111-8111-111111111111&conversation=33333333-3333-4333-8333-333333333333",
    spaces_list_from_address: "&spaces=open"
  };
  if (scenarioName === "spaces_account_menu" || ADDRESSES[scenarioName] || scenarioName.indexOf("spaces_greeting") === 0 ||
      (scenarioName === "spaces_delete_uncertain_reconfirm_once_1280x800" || scenarioName.indexOf("spaces_delete_active_") === 0)) {
    document.documentElement.setAttribute("data-kalillac-accounts", "on");
  }
  if (ADDRESSES[scenarioName]) {
    history.replaceState(null, "", location.pathname + location.search + ADDRESSES[scenarioName]);
  }


  // Files scenarios: the page is marked as a files deployment before app.js runs, and the account
  // probe (GET /api/files) app.js then makes is answered first.
  if (scenarioName.indexOf("images_") === 0) {
    document.documentElement.setAttribute("data-kalillac-files", "on");
    document.documentElement.setAttribute("data-kalillac-images", "on");
    queue.push({ status: 200, json: { files: [], can_add: true } });
  }
  if (scenarioName === "files_offered" || scenarioName === "files_offered_no_access"
      || scenarioName === "files_edit_confirm" || scenarioName === "files_summarize"
      || scenarioName.indexOf("files_offered_menu") === 0) {
    document.documentElement.setAttribute("data-kalillac-files", "on");
    // Any signed-in account may list its own files (F6): an account that may not add any (Free, or
    // after Premium ends) is answered 200 with can_add false, and its own files listed. Without an account
    // the answer is 401.
    var noAccess = scenarioName === "files_offered_no_access" || scenarioName === "files_offered_menu_free";
    queue.push(scenarioName === "files_offered_menu_signed_out" ? { status: 401, json: { error: "not_authenticated" } }
      : !noAccess ? { status: 200, json: { files: [], can_add: true } }
      : { status: 200, json: { can_add: false, files: [{ id: "EeEeEeEeEeEeEeEeEeEeEe", filename: "kept.pdf",
                                                          available: true }] } });
  }

  // ---- scenario page: the End & erase timeout, under the scenario's control --
  // app.js aborts an erase request after 10 seconds. Those timers are held
  // here instead of running, so a scenario fires them when it chooses and
  // never waits ten seconds; every other timer is real.
  var ERASE_TIMEOUT_MS = 10000;
  var eraseTimers = [];
  // A new Space conversation's bounded wait (25 seconds) is held the same way.
  var CREATE_TIMEOUT_MS = 25000;
  var creationTimers = [];
  var realSetTimeout = window.setTimeout;
  var realClearTimeout = window.clearTimeout;

  // The daily-limit pause lifts at the next 00:00 UTC by the device clock.
  // The clock is fixed at noon UTC, so that timer is about twelve hours long;
  // timers of a minute or more are held here and fired by a scenario.
  var FIXED_NOW = Date.UTC(2026, 9, 30, 12, 0, 0);
  Date.now = function () { return FIXED_NOW; };
  var LONG_TIMER_MS = 60000;
  var longTimers = [];

  // The End & erase notice counts its 12 seconds in 250 ms ticks. Those
  // intervals are held too, and a scenario advances them tick by tick.
  var RECEIPT_TICK_MS = 250;
  var tickers = [];
  var realSetInterval = window.setInterval;
  var realClearInterval = window.clearInterval;

  window.setTimeout = function (fn, delay) {
    if (delay === ERASE_TIMEOUT_MS) {
      var timer = { id: "erase-timer-" + eraseTimers.length, fn: fn, cleared: false, fired: false };
      eraseTimers.push(timer);
      return timer.id;
    }
    if (delay === CREATE_TIMEOUT_MS) {
      var held25 = { id: "creation-timer-" + creationTimers.length, fn: fn, cleared: false, fired: false };
      creationTimers.push(held25);
      return held25.id;
    }
    if (delay >= LONG_TIMER_MS) {
      var held = { id: "long-timer-" + longTimers.length, fn: fn, delay: delay, cleared: false, fired: false };
      longTimers.push(held);
      return held.id;
    }
    return realSetTimeout.apply(window, arguments);
  };

  window.clearTimeout = function (id) {
    for (var i = 0; i < eraseTimers.length; i++) {
      if (eraseTimers[i].id === id) { eraseTimers[i].cleared = true; return; }
    }
    for (var j = 0; j < longTimers.length; j++) {
      if (longTimers[j].id === id) { longTimers[j].cleared = true; return; }
    }
    for (var c = 0; c < creationTimers.length; c++) {
      if (creationTimers[c].id === id) { creationTimers[c].cleared = true; return; }
    }
    return realClearTimeout.apply(window, arguments);
  };

  window.setInterval = function (fn, delay) {
    if (delay === RECEIPT_TICK_MS) {
      var ticker = { id: "ticker-" + tickers.length, fn: fn, cleared: false };
      tickers.push(ticker);
      return ticker.id;
    }
    return realSetInterval.apply(window, arguments);
  };

  window.clearInterval = function (id) {
    for (var i = 0; i < tickers.length; i++) {
      if (tickers[i].id === id) { tickers[i].cleared = true; return; }
    }
    return realClearInterval.apply(window, arguments);
  };

  function abortError() {
    return new DOMException("The user aborted a request.", "AbortError");
  }

  function respond(spec, signal) {
    if (spec.reject) {
      return Promise.reject(new TypeError(spec.reject));
    }

    if (spec.hang) {
      return new Promise(function (resolve, reject) {
        if (signal) signal.addEventListener("abort", function () { reject(abortError()); });
      });
    }

    // Pending until the scenario settles it by name (api.settle), so
    // completion order is explicit. ignoreAbort models a response that
    // arrives even though the request was aborted.
    if (spec.defer) {
      return new Promise(function (resolve, reject) {
        deferred[spec.defer] = { resolve: resolve, reject: reject };
        if (signal && !spec.ignoreAbort) {
          signal.addEventListener("abort", function () { reject(abortError()); });
        }
      });
    }

    var headers = { "Content-Type": spec.contentType || "application/json" };
    if (spec.headers) Object.keys(spec.headers).forEach(function (name) { headers[name] = spec.headers[name]; });
    var response;

    if (spec.bodyError) {
      var stream = new ReadableStream({
        start: function (c) { c.error(new TypeError("RAW-STREAM-SECRET body failed")); }
      });
      response = new Response(stream, { status: spec.status || 200, headers: headers });
    } else {
      var body = spec.json !== undefined ? JSON.stringify(spec.json) : (spec.body || "");
      // A 204 has no body at all (the Response constructor refuses one, even empty).
      response = new Response(spec.status === 204 ? null : body, { status: spec.status || 200, headers: headers });
    }

    if (!spec.delay) return Promise.resolve(response);

    return new Promise(function (resolve, reject) {
      var timer = setTimeout(function () { resolve(response); }, spec.delay);
      if (signal) signal.addEventListener("abort", function () {
        clearTimeout(timer);
        reject(abortError());
      });
    });
  }

  // GET /api/chat/reasoning-modes (a reasoning deployment's one question on load) is answered here, outside
  // the scripted queue, and recorded on its own: every mode by default, Quick and Balanced for a Free account.
  var modeRequests = [];
  var FREE_MODES = scenarioName === "reasoning_free_account" || scenarioName.indexOf("reasoning_learn_more") === 0 ||
                   scenarioName.indexOf("reasoning_keyboard") === 0 || scenarioName === "reasoning_anonymous" ||
                   (scenarioName.indexOf("reasoning_preferences") === 0 && scenarioName.indexOf("_premium") === -1);
  var FREE_ANSWER = { status: 200, json: { modes: ["quick", "balanced"], default: "balanced", premium: ["deep"] } };
  var MODES_ANSWERS = {
    // The availability question fails every time it is asked: the proxy's own 500, as when the application
    // behind it is down.
    reasoning_modes_failed: { status: 500, body: "Internal Server Error", contentType: "text/plain; charset=utf-8" },
    // A lost connection, then a gateway error, then the Free answer on the second retry.
    reasoning_modes_recovers: [{ reject: "Failed to fetch" }, { status: 502, body: "" }, FREE_ANSWER],
    // The Free answer, late.
    reasoning_modes_delayed: { status: 200, json: FREE_ANSWER.json, delay: 1500 },
    // A 200 that names no mode this page knows: not an answer.
    reasoning_modes_malformed: { status: 200, json: { modes: ["turbo"], default: "turbo", premium: [] } },
    // The server's default is Quick (as the development preview configures it), not the page's Balanced.
    reasoning_server_default: { status: 200, json: { modes: ["quick", "balanced"], default: "quick", premium: ["deep"] } }
  };
  var MODES_ANSWER = MODES_ANSWERS[scenarioName] ? MODES_ANSWERS[scenarioName]
    : scenarioName === "reasoning_unoffered"
    // A deployment that offers Deep to no plan: it is in neither list.
    ? { status: 200, json: { modes: ["quick", "balanced"], default: "balanced", premium: [] } }
    : scenarioName === "reasoning_premium_unstated"
      // An answer without the premium list: nothing may be called Premium on the strength of it.
      ? { status: 200, json: { modes: ["quick", "balanced"], default: "balanced" } }
      : FREE_MODES
        ? { status: 200, json: { modes: ["quick", "balanced"], default: "balanced", premium: ["deep"] } }
        // An account that has every mode (Premium, with Deep enabled): the server lists nothing more to add.
        : { status: 200, json: { modes: ["quick", "balanced", "deep"], default: "balanced", premium: [] } };

  // GET /api/account/entitlements (asked once the Spaces answer shows an account) is answered here too:
  // Premium for the account-menu scenario, Free otherwise.
  var planRequests = [];
  var PLAN_ANSWER = { status: 200, json: { entitlements: { tier: scenarioName === "spaces_account_menu" ? "paid" : "free" } } };
  if (scenarioName === "spaces_signed_out_accounts") {
    document.documentElement.setAttribute("data-kalillac-accounts", "on");
  }

  // GET /api/account/me (Phase 4C.2: asked first, on load, on every accounts deployment; it establishes whom the page
  // shows and greets a named account) is answered
  // here too, and recorded on its own. By default the account has no name, so the workspace is as before; the
  // greeting scenarios name it (a list answers the requests in turn, its last entry any later one).
  var meRequests = [];
  // My Spaces (Phase 5 navigation): the side panel's and the drawer's background reads (fetch priority "low") are
  // answered here, outside the queue, so every scenario's own request order is unchanged. A scenario may set what they
  // answer: NAV_ANSWERS.spaces (the list), NAV_ANSWERS.conversations[spaceId] (a Space's conversations); either may be
  // a function of the URL. They are recorded in navRequests.
  var navRequests = [];
  var NAV_ANSWERS = { spaces: { status: 200, json: { spaces: [], next_cursor: null } }, conversations: {} };
  var ME_NAMED = null, ME_NAMED_PREFERRING = null, setPageVisibility = null;
  var ACCOUNT = { id: "0f0e0d0c-0b0a-4909-8807-060504030201", email: "member@example.test", created_at: "2026-03-14T09:30:00+00:00" };
  function named(name) {
    var user = { id: ACCOUNT.id, email: ACCOUNT.email, created_at: ACCOUNT.created_at };
    if (name !== undefined) user.display_name = name;
    return { status: 200, json: { user: user } };
  }
  var ME_ANSWERS = {
    spaces_greeting_1280x800: named("FoxTrout"),
    spaces_greeting_long_360x640: named("WWWWWWWWWWWWWWWWWWWWWWWWWWWWWWWW"),
    spaces_greeting_long_words_360x640: named("Maximiliana Featherstonehaughs J"),
    spaces_greeting_markup: named("<img src=x onerror=__g=1>"),
    spaces_greeting_override: named("Fox" + String.fromCharCode(0x202e) + "Trout"),
    spaces_greeting_unavailable: { status: 503, json: { error: "account_unavailable" } },
    spaces_greeting_restored: [named("FoxTrout"), named("NovaRaven"), { status: 401, json: { error: "not_authenticated" } }],
    // Phase 4C.2 corrections: the tab hidden and shown again, answers held and released in any order.
    spaces_greeting_hide_return: [named("FoxTrout")],
    spaces_greeting_switched_while_hidden: [named("FoxTrout"), named("NovaRaven")],
    spaces_greeting_unavailable_on_return: [named("FoxTrout"), { status: 503, json: { error: "account_unavailable" } }],
    spaces_greeting_signed_out_on_return: [named("FoxTrout"), { status: 401, json: { error: "not_authenticated" } }],
    spaces_greeting_malformed_on_return: [named("FoxTrout"), { status: 200, body: "{not json", contentType: "application/json" },
                                          { status: 200, json: { account: { display_name: "NovaRaven" } } },
                                          { status: 200, body: "<html>proxy</html>", contentType: "text/html" }],
    spaces_greeting_late_after_hide: [named("FoxTrout"), { defer: "late" }, named("FoxTrout")],
    spaces_greeting_out_of_order: [named("FoxTrout"), { defer: "A" }, { defer: "B" }],
    spaces_greeting_sign_out_pending: [named("FoxTrout"), { defer: "P" }],
    // Phase 4C.2 frontend authentication corrections: on an accounts deployment the chat asks /me first, on load, and
    // it alone establishes whom the page shows. A visitor's scenarios answer it as the server would (401), consistent
    // with their Spaces answer.
    spaces_signed_out_accounts: { status: 401, json: { error: "not_authenticated" } },
    reasoning_anonymous: { status: 401, json: { error: "not_authenticated" } }
  };
  // Phase 4C.3: the account's preferences, reported by /me beside the user.
  function preferring(mode, length) {
    var answer = named(undefined);
    answer.json.preferences = { reasoning_mode: mode, response_length: length };
    return answer;
  }
  ME_ANSWERS.reasoning_preferences_concise = preferring("quick", "concise");
  ME_ANSWERS.reasoning_preferences_standard = preferring("balanced", "standard");
  ME_ANSWERS.reasoning_preferences_lapsed = preferring("deep", "detailed");
  ME_ANSWERS.accounts_signed_in_menu = preferring(null, "standard");
  // Phase 4C.3 acceptance correction: a genuinely new conversation starts with the account's current default.
  ME_ANSWERS.reasoning_preferences_new_conversation = preferring("quick", "standard");
  ME_ANSWERS.reasoning_preferences_erase = preferring("quick", "standard");
  ME_ANSWERS.reasoning_preferences_delayed_choice = [preferring("quick", "standard"), { defer: "me" }];
  ME_ANSWERS.reasoning_preferences_changed_default = [preferring("quick", "standard"), { defer: "me" }];
  ME_ANSWERS.reasoning_preferences_begun = [preferring("quick", "standard"), { defer: "me" }];
  ME_ANSWERS.reasoning_preferences_lapsed_new = preferring("deep", "detailed");
  ME_ANSWERS.reasoning_preferences_premium_new = preferring("deep", "standard");
  ME_ANSWERS.reasoning_preferences_none_new = preferring(null, "standard");
  ME_ANSWERS.reasoning_preferences_anonymous = { status: 401, json: { error: "not_authenticated" } };
  // Another account than the one shown answers: the page is replaced, and that account's default never reaches it.
  (function () {
    var other = preferring("quick", "concise");
    other.json.user.id = "1a2b3c4d-5e6f-4a0b-9c1d-2e3f4a5b6c7d";
    other.json.user.email = "other@example.test";
    ME_ANSWERS.reasoning_preferences_switched = [preferring("balanced", "standard"), other];
  })();
  ME_ANSWERS.reasoning_preferences_space = preferring("quick", "standard");
  // This account until the scenario switches it (however often the page asks), then another one.
  var creationAccountSwitched = false;
  (function () {
    var mine = named("FoxTrout"), other = named("NovaRaven");
    other.json.user.id = "1a2b3c4d-5e6f-4a0b-9c1d-2e3f4a5b6c7d";
    other.json.user.email = "other@example.test";
    ME_ANSWERS.spaces_greeting_creation_account_switch = {
      status: 200,
      get json() { return creationAccountSwitched ? other.json : mine.json; }
    };
  })();
  // The same account, answered at once, or held under the name in meHold while the scenario sets one.
  var meHold = null;
  (function () {
    var mine = named("FoxTrout");
    var held = { status: 200, json: mine.json, get defer() { return meHold; } };
    ME_ANSWERS.spaces_greeting_creation_reconfirm = held;
    ME_ANSWERS.spaces_greeting_creation_return = held;
    ME_ANSWERS.spaces_delete_uncertain_reconfirm_once_1280x800 = held;
    ["during_check", "after_check", "while_withheld", "while_sending", "after_sending", "sending_and_check",
     "other_while_sending"].forEach(function (n) { ME_ANSWERS["spaces_delete_active_" + n + "_1280x800"] = held; });
  })();
  ME_ANSWERS.reasoning_preferences_space_start_beside_empty = preferring("quick", "standard");
  ME_ANSWERS.reasoning_preferences_space_start_create = preferring("quick", "standard");
  var ME_ANSWER = ME_ANSWERS[scenarioName] || named(undefined);
  ME_NAMED_PREFERRING = preferring;
  ME_NAMED = named;

  // The greeting scenarios control the page's visibility (a hidden or shown tab), as the browser reports it.
  var pageVisibility = "visible";
  if (scenarioName.indexOf("spaces_greeting") === 0 || (scenarioName === "spaces_delete_uncertain_reconfirm_once_1280x800" || scenarioName.indexOf("spaces_delete_active_") === 0)) {
    Object.defineProperty(document, "visibilityState", { configurable: true, get: function () { return pageVisibility; } });
    Object.defineProperty(document, "hidden", { configurable: true, get: function () { return pageVisibility === "hidden"; } });
  }
  setPageVisibility = function (value) {
    pageVisibility = value;
    document.dispatchEvent(new Event("visibilitychange"));
  };

  // Phase 4C.2 protected-state correction: when the server names another account (or none) than the one whose
  // content the chat shows, the chat replaces itself with a new /app/. The scenario page records that request and
  // stays where it is, so what the chat showed meanwhile, and that it asked nothing more, can still be read.
  var replacements = [];
  if (window.navigation && typeof window.navigation.addEventListener === "function") {
    window.navigation.addEventListener("navigate", function (event) {
      if (event.navigationType !== "replace" || !event.cancelable) return;
      var to = new URL(event.destination.url);
      replacements.push(to.pathname + to.search);
      event.preventDefault();
    });
  }

  // The browser's own fetch, kept for the harness's real round trips to its server (never for the page's requests).
  var serverFetch = window.fetch.bind(window);

  window.fetch = function (url, init) {
    if (init && init.priority === "low" && /^\/api\/spaces(\?|\/)/.test(String(url))) {
      // The navigation scenarios' lists are in place before the page's first read (it may come before the scenario runs).
      if (scenarioName.indexOf("spaces_nav_") === 0 && !navListsSet) navLists();
      navRequests.push({ url: String(url), method: init.method || "GET", headers: init.headers || null });
      var inSpace = /^\/api\/spaces\/([^/?]+)\/conversations/.exec(String(url));
      var navAnswer = inSpace
        ? (NAV_ANSWERS.conversations[inSpace[1]] || { status: 200, json: { conversations: [], next_cursor: null } })
        : NAV_ANSWERS.spaces;
      if (typeof navAnswer === "function") navAnswer = navAnswer(String(url));
      return respond(navAnswer, init.signal || null);
    }
    if (String(url) === "/api/account/me") {
      meRequests.push({ url: String(url), method: init && init.method, credentials: init && init.credentials,
                        cache: init && init.cache, redirect: init && init.redirect, body: init && init.body || null });
      return respond(Array.isArray(ME_ANSWER)
        ? ME_ANSWER[Math.min(meRequests.length, ME_ANSWER.length) - 1] : ME_ANSWER, null);
    }
    if (String(url) === "/api/account/entitlements") {
      planRequests.push({ url: String(url), method: init && init.method });
      return respond(PLAN_ANSWER, null);
    }
    if (String(url) === "/api/chat/reasoning-modes") {
      modeRequests.push({ url: String(url), method: init && init.method });
      // A list answers the requests in turn; its last entry answers any later one.
      return respond(Array.isArray(MODES_ANSWER)
        ? MODES_ANSWER[Math.min(modeRequests.length, MODES_ANSWER.length) - 1] : MODES_ANSWER, null);
    }
    var record = { url: String(url), method: init && init.method };
    try { record.body = JSON.parse(init.body); } catch (e) { record.body = null; }
    record.keepalive = !!(init && init.keepalive);
    record.contentType = init && init.headers ? init.headers["Content-Type"] || null : null;
    record.hasSignal = !!(init && init.signal);
    record.aborted = false;
    if (init && init.signal) {
      init.signal.addEventListener("abort", function () { record.aborted = true; });
    }
    requests.push(record);

    var spec = queue.shift();
    if (!spec) return Promise.reject(new TypeError("HARNESS: no scripted response"));
    // An exception thrown by fetch itself, at once (not a rejected promise): the page's own handling is tested.
    if (spec.throwNow) throw new TypeError(spec.throwNow);
    return respond(spec, init && init.signal);
  };

  // ---- scenario page: scripted clipboard -----------------------------------------
  /* Headless browsers do not reliably settle real clipboard writes, so the
     clipboard is scripted like fetch: it records what Copy wrote. */
  var copied = [];
  try {
    Object.defineProperty(navigator, "clipboard", {
      configurable: true,
      value: {
        writeText: function (value) { copied.push(String(value)); return Promise.resolve(); }
      }
    });
  } catch (e) { /* leave the real clipboard */ }

  // ---- scenario page: DOM driver ------------------------------------------------
  function $(id) { return document.getElementById(id); }

  function text(el) { return el ? el.textContent : null; }

  // The daily-limit dialog's state; the cancel event's default is recorded
  // by cancelDialog below.
  var lastCancelPrevented = null;

  function dialogState() {
    var dialog = $("limit-dialog");
    if (!dialog) return null;
    var modal = false;
    try { modal = dialog.open && dialog.matches(":modal"); } catch (e) { modal = null; }
    return {
      open: dialog.open,
      modal: modal,
      text: dialog.textContent.replace(/\s+/g, " ").trim(),
      focusIsOk: document.activeElement === $("limit-dialog-ok"),
      cancelPrevented: lastCancelPrevented
    };
  }

  function snapshot(label) {
    var input = $("composer-input");
    var button = $("send-btn");
    var empty = $("empty");

    return {
      label: label,
      users: Array.prototype.map.call(
        document.querySelectorAll("#thread .msg-user .bubble"), text),
      assistants: Array.prototype.map.call(
        document.querySelectorAll("#thread .msg-assistant"), function (row) {
          var body = row.querySelector(".md");
          return {
            html: body ? body.innerHTML : null,
            text: text(body),
            notes: Array.prototype.map.call(
              row.querySelectorAll(".error-note, .notice-note"), function (n) {
                return { kind: n.className, text: n.textContent };
              }),
            actions: Array.prototype.map.call(
              row.querySelectorAll(".msg-action span"), text),
            visibleActionBar: !!row.querySelector(".msg-actions.is-visible")
          };
        }),
      rowOrder: Array.prototype.map.call(
        document.querySelectorAll("#thread .msg"), function (row) {
          return row.classList.contains("msg-user") ? "user" : "assistant";
        }),
      threadText: text($("thread")),
      composer: input.value,
      readOnly: input.readOnly,
      heightStyle: input.style.height,
      sendLabel: button.getAttribute("aria-label"),
      sendIsStop: button.classList.contains("is-stop"),
      sendDisabled: button.disabled,
      emptyShown: !!(empty && empty.isConnected),
      conversationEmpty: $("conversation").classList.contains("is-empty"),
      focusIsComposer: document.activeElement === input,
      requestCount: requests.length,
      limitDialog: dialogState(),
      limitNotice: limitNoticeState(),
      sendDescribedBy: button.getAttribute("aria-describedby"),
      erase: eraseState()
    };
  }

  function limitNoticeState() {
    var notice = $("limit-notice");
    if (!notice) return null;
    return {
      shown: !notice.hidden && getComputedStyle(notice).display !== "none",
      text: notice.textContent.replace(/\s+/g, " ").trim(),
      role: notice.getAttribute("role"),
      live: notice.getAttribute("aria-live"),
      count: document.querySelectorAll(".limit-notice:not([hidden])").length,
      armedResets: longTimers.filter(function (t) { return !t.cleared && !t.fired; }).length
    };
  }

  function eraseState() {
    var button = $("erase-btn");
    var dialog = $("erase-dialog");
    var receipt = $("erase-receipt");
    if (!button || !dialog || !receipt) return null;
    var modal = false;
    try { modal = dialog.open && dialog.matches(":modal"); } catch (e) { modal = null; }
    var retry = $("erase-retry");
    return {
      buttonDisabled: button.disabled,
      buttonText: button.textContent.replace(/\s+/g, " ").trim(),
      dialogOpen: dialog.open,
      dialogModal: modal,
      dialogText: dialog.textContent.replace(/\s+/g, " ").trim(),
      focusIsCancel: document.activeElement === $("erase-dialog-cancel"),
      focusIsButton: document.activeElement === button,
      receiptShown: !receipt.hidden,
      receiptText: text($("erase-receipt-text")),
      receiptNote: $("erase-receipt-note").hidden ? null : text($("erase-receipt-note")),
      retryShown: !retry.hidden,
      retryDisabled: retry.disabled,
      receiptRole: receipt.getAttribute("role"),
      receiptLive: receipt.getAttribute("aria-live"),
      receiptDisplay: getComputedStyle(receipt).display,
      receiptHeight: receipt.getBoundingClientRect().height,
      receiptLeaving: receipt.classList.contains("is-leaving"),
      dismissText: text($("erase-receipt-dismiss")),
      focusIsConfirm: document.activeElement === $("erase-dialog-confirm"),
      armedTickers: tickers.filter(function (t) { return !t.cleared; }).length
    };
  }

  var steps = [];

  var api = {
    // A user edit: set the composer text and fire the input event it causes.
    type: function (value) {
      var input = $("composer-input");
      input.value = value;
      input.dispatchEvent(new Event("input", { bubbles: true }));
    },
    clickSend: function () { $("send-btn").click(); },
    send: function (value) { api.type(value); api.clickSend(); return wait(30); },
    stop: function () { $("send-btn").click(); return wait(30); },
    wait: wait,
    // Click the last action button whose label is `label`.
    clickAction: function (label) {
      var buttons = document.querySelectorAll("#thread .msg-action");
      for (var i = buttons.length - 1; i >= 0; i--) {
        if (text(buttons[i].querySelector("span")) === label) {
          buttons[i].click();
          return wait(30);
        }
      }
      throw new Error("no action " + label);
    },
    // Click the action labelled `label` on the assistant row at `index`
    // (0 = the first assistant row in the thread).
    clickActionInRow: function (index, label) {
      var row = document.querySelectorAll("#thread .msg-assistant")[index];
      var buttons = row ? row.querySelectorAll(".msg-action") : [];
      for (var i = 0; i < buttons.length; i++) {
        if (text(buttons[i].querySelector("span")) === label) {
          buttons[i].click();
          return wait(30);
        }
      }
      throw new Error("no action " + label + " on assistant row " + index);
    },
    // Make the vendored sanitizer fail once, to simulate a rendering failure.
    breakSanitizeOnce: function () {
      var original = window.DOMPurify.sanitize;
      window.DOMPurify.sanitize = function () {
        window.DOMPurify.sanitize = original;
        throw new Error("SANITIZE-SECRET render failed");
      };
    },
    snap: function (label) { steps.push(snapshot(label)); },
    snapshotOnly: function (label) { return snapshot(label); },
    push: function (snap) { steps.push(snap); },
    // The daily-limit dialog's three close paths, a click inside its panel,
    // the showModal() fallback and a layout measurement.
    clickDialogOk: function () { $("limit-dialog-ok").click(); return wait(30); },
    cancelDialog: function () {
      var event = new Event("cancel", { cancelable: true });
      $("limit-dialog").dispatchEvent(event);
      lastCancelPrevented = event.defaultPrevented;
      return wait(30);
    },
    clickDialogBackdrop: function () {
      $("limit-dialog").dispatchEvent(new MouseEvent("click", { bubbles: true, cancelable: true }));
      return wait(30);
    },
    clickDialogTitle: function () { $("limit-dialog-title").click(); return wait(30); },
    removeShowModal: function () { HTMLDialogElement.prototype.showModal = undefined; },
    // Rendered fenced code: highlighting, token colors, markup, text and
    // page safety, plus layout, as one snapshot.
    inspectCode: function (label) {
      var snap = snapshot(label);
      snap.code = Array.prototype.map.call(
        document.querySelectorAll("#thread .msg-assistant pre > code"), function (code) {
          var match = /(?:^|\s)language-([\w#+.-]+)/.exec(code.className || "");
          var colors = {}, tags = {}, attrs = {};
          Array.prototype.forEach.call(code.querySelectorAll("span"), function (span) {
            if (!(span.className in colors)) colors[span.className] = getComputedStyle(span).color;
          });
          Array.prototype.forEach.call(code.querySelectorAll("*"), function (el) {
            tags[el.tagName.toLowerCase()] = true;
            Array.prototype.forEach.call(el.attributes, function (a) { attrs[a.name] = true; });
          });
          var pre = code.parentNode.getBoundingClientRect();
          return {
            language: match ? match[1] : "",
            highlighted: code.classList.contains("hljs"),
            text: code.textContent,
            spans: code.querySelectorAll("span").length,
            colors: colors,
            tags: Object.keys(tags),
            attrs: Object.keys(attrs),
            plainColor: getComputedStyle(code).color,
            preRight: pre.right,
            preScrolls: code.parentNode.scrollWidth > code.parentNode.clientWidth
          };
        });
      snap.inlineCode = Array.prototype.map.call(
        document.querySelectorAll("#thread .msg-assistant :not(pre) > code"), function (c) {
          return { text: c.textContent, spans: c.querySelectorAll("span").length, highlighted: c.classList.contains("hljs") };
        });
      snap.prose = Array.prototype.map.call(
        document.querySelectorAll("#thread .msg-assistant .md > p"), text);
      snap.page = {
        scripts: document.querySelectorAll("#thread script").length,
        images: document.querySelectorAll("#thread img").length,
        alerts: window.__alerts || [],
        executed: !!window.__executed,
        viewport: [window.innerWidth, window.innerHeight],
        overflowX: document.documentElement.scrollWidth - document.documentElement.clientWidth
      };
      steps.push(snap);
    },
    measureDialog: function (label) {
      var snap = snapshot(label);
      var dialog = $("limit-dialog");
      var box = dialog.getBoundingClientRect();
      var ok = $("limit-dialog-ok").getBoundingClientRect();
      snap.layout = {
        viewport: [window.innerWidth, window.innerHeight],
        dialog: [box.left, box.top, box.right, box.bottom],
        button: [ok.left, ok.top, ok.right, ok.bottom],
        dialogOverflowX: dialog.scrollWidth - dialog.clientWidth,
        dialogOverflowY: dialog.scrollHeight - dialog.clientHeight,
        pageOverflowX: document.documentElement.scrollWidth - document.documentElement.clientWidth
      };
      steps.push(snap);
    },
    clickErase: function () { $("erase-btn").click(); return wait(30); },
    confirmErase: function () { $("erase-dialog-confirm").click(); return wait(60); },
    cancelEraseButton: function () { $("erase-dialog-cancel").click(); return wait(30); },
    escapeEraseDialog: function () {
      var event = new Event("cancel", { cancelable: true });
      $("erase-dialog").dispatchEvent(event);
      lastCancelPrevented = event.defaultPrevented;
      return wait(30);
    },
    clickEraseBackdrop: function () {
      $("erase-dialog").dispatchEvent(new MouseEvent("click", { bubbles: true, cancelable: true }));
      return wait(30);
    },
    clickRetryErase: function () { $("erase-retry").click(); return wait(60); },
    // Every other way to submit: Enter in the field, the form's own submit
    // and a click on Send even while it is disabled.
    pressEnter: function () {
      $("composer-input").dispatchEvent(new KeyboardEvent("keydown",
        { key: "Enter", code: "Enter", bubbles: true, cancelable: true }));
      return wait(30);
    },
    submitForm: function () { $("composer").requestSubmit(); return wait(30); },
    // Fires the held daily-limit release (the next 00:00 UTC).
    fireLimitReset: function () {
      longTimers.forEach(function (timer) {
        if (!timer.cleared && !timer.fired) { timer.fired = true; timer.fn(); }
      });
      return wait(30);
    },
    longTimerDelays: function () {
      return longTimers.map(function (t) { return t.delay; });
    },
    // Advances the End & erase notice countdown by n ticks of 250 ms.
    tickReceipt: function (n) {
      for (var k = 0; k < n; k++) {
        tickers.forEach(function (ticker) { if (!ticker.cleared) ticker.fn(); });
      }
      return wait(0);
    },
    hoverReceipt: function (on) {
      $("erase-receipt").dispatchEvent(new MouseEvent(on ? "mouseenter" : "mouseleave"));
      return wait(0);
    },
    focusDismiss: function () { $("erase-receipt-dismiss").focus(); return wait(0); },
    blurDismiss: function () { $("erase-receipt-dismiss").blur(); return wait(0); },
    clickDismiss: function () { $("erase-receipt-dismiss").click(); return wait(0); },
    // prefers-reduced-motion: reduce, as app.js reads it at dismissal time.
    forceReducedMotion: function () {
      var real = window.matchMedia.bind(window);
      window.matchMedia = function (query) {
        if (query === "(prefers-reduced-motion: reduce)") return { matches: true, media: query };
        return real(query);
      };
    },
    // A Tab (or Shift+Tab) key press inside the open erase dialog.
    tabInEraseDialog: function (shift) {
      var event = new KeyboardEvent("keydown", { key: "Tab", code: "Tab", shiftKey: !!shift,
                                                bubbles: true, cancelable: true });
      document.activeElement.dispatchEvent(event);
      return wait(10);
    },
    focusEraseConfirm: function () { $("erase-dialog-confirm").focus(); return wait(10); },
    // Completes a deferred response with an ordinary spec.
    settle: function (name, spec) {
      var pending = deferred[name];
      if (!pending) throw new Error("HARNESS: nothing deferred as " + name);
      delete deferred[name];
      respond(spec, null).then(pending.resolve, pending.reject);
      return wait(60);
    },
    // Fires every creation timeout that is still armed.
    fireCreationTimeouts: function () {
      creationTimers.forEach(function (timer) {
        if (!timer.cleared && !timer.fired) { timer.fired = true; timer.fn(); }
      });
      return wait(60);
    },
    // Fires every erase timeout that is still armed.
    fireEraseTimeouts: function () {
      eraseTimers.forEach(function (timer) {
        if (!timer.cleared && !timer.fired) { timer.fired = true; timer.fn(); }
      });
      return wait(60);
    },
    respondWith: function () {
      for (var i = 0; i < arguments.length; i++) queue.push(arguments[i]);
    },
    // The files a reply shows, the attach control and the attachments row.
    files: function (label) {
      var attach = $("attach-btn"), list = $("attachments");
      steps.push({
        label: label,
        chips: Array.prototype.map.call(document.querySelectorAll("#thread .file-chip"), function (chip) {
          return { href: chip.getAttribute("href"), download: chip.getAttribute("download"),
                   name: text(chip.querySelector(".file-name")), meta: text(chip.querySelector(".file-meta")),
                   html: !!chip.querySelector("img, script, iframe, svg") };  // Any element from a name.
        }),
        attachShown: !!attach && !attach.hidden,
        attachments: list ? Array.prototype.map.call(list.querySelectorAll(".attachment-name"), text) : null,
        attachmentsShown: !!list && !list.hidden,
        thumbs: list ? Array.prototype.map.call(list.querySelectorAll(".attachment img"), function (img) {
          return { blob: img.src.indexOf("blob:") === 0, alt: img.getAttribute("alt") };
        }) : null,
        accept: $("attach-input") ? $("attach-input").accept : null,
        status: $("attach-status") && !$("attach-status").hidden ? text($("attach-status")) : null
      });
    },
    // The header's account link (present only on an accounts deployment).
    // What the Spaces controls show, and how many requests have been made.
    spaces: function (label) {
      var dialog = $("spaces-dialog");
      var bar = $("space-bar");
      var status = $("session-status");
      var erase = $("erase-btn");
      steps.push({
        label: label,
        button: Array.prototype.map.call(document.querySelectorAll(".app-header .spaces-button"), text),
        dialogOpen: !!(dialog && dialog.open),
        title: text($("spaces-dialog-title")),
        status: text($("spaces-status")),
        items: Array.prototype.map.call(document.querySelectorAll("#spaces-list .spaces-item"), function (b) {
          return b.textContent;
        }),
        back: !!$("spaces-back") && !$("spaces-back").hidden,
        barShown: !!bar && !bar.hidden,
        barText: bar ? bar.textContent.replace(/\s+/g, " ").trim() : null,
        save: $("space-save") ? [$("space-save").getAttribute("data-state"), text($("space-save-text")),
                                 $("space-save").getAttribute("role"), !!$("space-save").title] : null,
        searchShown: !!$("spaces-search") && !$("spaces-search").hidden,
        mode: $("spaces-dialog-panel").getAttribute("data-mode"),
        // What is on screen, not only the attribute: a display rule can override [hidden].
        sessionStatusShown: !!status && getComputedStyle(status).display !== "none",
        eraseShown: !!erase && getComputedStyle(erase).display !== "none",
        requestCount: requests.length
      });
    },
    clickSpaces: function () { document.querySelector(".app-header .spaces-button").click(); return wait(80); },
    clickSpacesItem: async function (index) {
      // The list is drawn after its scripted response: wait for it rather than for a fixed pause.
      var item = await until(function () { return document.querySelectorAll("#spaces-list .spaces-item")[index]; }, "spaces item " + index);
      item.click();
      return wait(80);
    },
    createInSpaces: function (value) {
      $("spaces-new-name").value = value;
      $("spaces-new").requestSubmit();
      return wait(80);
    },
    spacesBack: function () { $("spaces-back").click(); return wait(80); },
    leaveSpace: function () { $("space-leave").click(); return wait(40); },
    account: function (label) {
      var links = document.querySelectorAll(".app-header .account-link");
      steps.push({
        label: label,
        plan: text($("app-plan")),
        links: Array.prototype.map.call(links, function (l) {
          return { href: l.getAttribute("href"), text: l.textContent, target: l.getAttribute("target") };
        }),
        requestCount: requests.length
      });
    },
    modes: function (label) {
      var picker = $("mode-picker");
      steps.push({
        label: label,
        pickerShown: !!picker && !picker.hidden,
        checked: picker ? Array.prototype.map.call(picker.querySelectorAll('[aria-checked="true"]'),
                                                   function (o) { return o.getAttribute("data-mode"); }) : null,
        focused: document.activeElement && document.activeElement.getAttribute("data-mode"),
        unavailable: picker ? Array.prototype.map.call(picker.querySelectorAll('[aria-disabled="true"]'),
                                                       function (o) { return o.getAttribute("data-mode"); }) : null,
        labels: picker ? Array.prototype.map.call(picker.querySelectorAll(".mode-option"), function (o) {
          return [text(o.querySelector(".mode-label")), !!o.querySelector("svg.mode-icon")];
        }) : null,
        note: $("mode-note") && !$("mode-note").hidden && !$("mode-note").classList.contains("is-quiet")
          ? text($("mode-note")) : null,
        // In the page and the tab order, but out of sight until its Learn more is focused.
        quietNote: $("mode-note") && !$("mode-note").hidden && $("mode-note").classList.contains("is-quiet")
          ? [text($("mode-note")), Math.round($("mode-note").getBoundingClientRect().width),
             $("mode-learn").tabIndex, getComputedStyle($("mode-learn")).visibility] : null,
        titles: picker ? Array.prototype.map.call(picker.querySelectorAll('[aria-disabled="true"]'), function (o) {
          return [o.getAttribute("data-mode"), o.title, o.querySelectorAll("svg.mode-lock").length,
                  text(o.querySelector(".sr-only"))];
        }) : null,
        learn: $("mode-learn") && !$("mode-note").hidden
          ? [$("mode-learn").tagName, $("mode-learn").type, text($("mode-learn")), $("mode-learn").getAttribute("aria-haspopup")]
          : null,
        // While the server's answer is not known: why no mode can be chosen.
        status: $("mode-status") && !$("mode-status").hidden ? [text($("mode-status")),
                                                              $("mode-status").getAttribute("role")] : null,
        busy: picker ? picker.getAttribute("aria-busy") : null,
        locks: picker ? picker.querySelectorAll("svg.mode-lock").length : null,
        modeRequests: modeRequests.length
      });
    },
    clickMode: function (mode) {
      document.querySelector('.mode-option[data-mode="' + mode + '"]').click();
      return wait(20);
    },
    keyOnMode: function (mode, key) {
      var option = document.querySelector('.mode-option[data-mode="' + mode + '"]');
      option.focus();
      option.dispatchEvent(new KeyboardEvent("keydown", { key: key, bubbles: true, cancelable: true }));
      return wait(20);
    },
    chooseFile: function (name, content) {
      var input = $("attach-input");
      var transfer = new DataTransfer();
      transfer.items.add(new File([content], name));
      input.files = transfer.files;
      input.dispatchEvent(new Event("change"));
      return wait(60);
    }
  };

  // ---- scenarios ---------------------------------------------------------------
  var SECRET = "RAW-SECRET OpenAI Tavily Traceback (most recent call last)";
  var ok = function (reply, sessionId) {
    return { status: 200, json: { reply: reply, session_id: sessionId || "s-1" } };
  };

  var CODES = {
    invalid_json: 400, invalid_body: 400, invalid_request: 422,
    empty_message: 422, message_too_long: 422, history_too_long: 422,
    processing_limit_reached: 422, busy: 429, request_cancelled: 499,
    service_unavailable: 503, model_provider_unavailable: 503,
    request_timeout: 504, internal_error: 500,
    session_ended: 409, unsupported_media_type: 415,
    // Phase 4C.2 chat account binding: an account mismatch, answered to a page that named no account (fixed copy).
    account_changed: 409,
    reasoning_mode_not_allowed: 403, files_require_premium: 403, not_authenticated: 401,
    daily_limit_reached: 429, account_processing_limit_reached: 429, account_unavailable: 403, too_many_images: 502, image_unavailable: 502,
    file_not_found: 404, file_assistant_unavailable: 502, model_output_unusable: 502,
    model_output_incomplete: 502, model_refused: 502, tool_limit_exceeded: 502,
    // A Space file send's refusals (Phase 3E).
    conversation_busy: 409, operation_recovery_unavailable: 503, operation_recovery_blocked: 503
  };

  // A failed send, then a deliberate new message that succeeds.
  async function failThenNewSend(spec, a) {
    a.respondWith(spec, ok("Fine."));
    await a.send("first question");
    a.snap("failed");
    await a.send("next question");
    a.snap("after-new-send");
  }

  var SCENARIOS = {};

  Object.keys(CODES).forEach(function (code) {
    SCENARIOS["code_" + code] = function (a) {
      return failThenNewSend(
        { status: CODES[code], json: { error: code, detail: SECRET, message: SECRET } }, a);
    };
  });

  SCENARIOS.bare_429 = function (a) { return failThenNewSend({ status: 429, body: "" }, a); };

  [502, 503, 504].forEach(function (status) {
    SCENARIOS["proxy_" + status] = function (a) {
      return failThenNewSend({
        status: status, contentType: "text/html",
        body: "<html><body><h1>" + status + " Bad Gateway</h1>nginx " + SECRET + "</body></html>"
      }, a);
    };
  });

  SCENARIOS.unknown_status = function (a) {
    return failThenNewSend({ status: 418, json: { error: "teapot", detail: SECRET } }, a);
  };
  SCENARIOS.fetch_reject = function (a) {
    return failThenNewSend({ reject: "Failed to fetch " + SECRET }, a);
  };
  SCENARIOS.reply_missing = function (a) {
    return failThenNewSend({ status: 200, json: { session_id: "s-1" } }, a);
  };
  SCENARIOS.reply_empty = function (a) { return failThenNewSend(ok(""), a); };
  SCENARIOS.reply_whitespace = function (a) { return failThenNewSend(ok("   \n\t "), a); };
  SCENARIOS.reply_not_string = function (a) {
    return failThenNewSend({ status: 200, json: { reply: 42 } }, a);
  };
  SCENARIOS.success_not_json = function (a) {
    return failThenNewSend({ status: 200, contentType: "text/plain", body: "ok " + SECRET }, a);
  };
  SCENARIOS.success_body_error = function (a) {
    return failThenNewSend({ status: 200, bodyError: true }, a);
  };
  SCENARIOS.success_error_code = function (a) {
    return failThenNewSend({ status: 200, json: { error: "busy" } }, a);
  };

  // A 2xx carrying both a reply and an error code is not a reply.
  SCENARIOS.success_reply_with_error = function (a) {
    return failThenNewSend({
      status: 200,
      json: { reply: "THIS MUST NOT BE RENDERED", error: "busy", detail: SECRET,
              session_id: "s-ambiguous" }
    }, a);
  };

  SCENARIOS.render_exception = async function (a) {
    a.respondWith(ok("**bold** " + SECRET), ok("Fine."));
    a.breakSanitizeOnce();
    await a.send("first question");
    a.snap("failed");
    await a.send("next question");
    a.snap("after-new-send");
  };

  SCENARIOS.success = async function (a) {
    a.respondWith(
      ok("Hello **world** <img src=x onerror=alert(1)><script>alert(2)</script>", "s-1"),
      ok("Second.", "s-1"));
    await a.send("first question");
    a.snap("first");
    await a.send("second question");
    a.snap("second");
  };

  SCENARIOS.stop = async function (a) {
    a.respondWith({ hang: true }, ok("Fine."));
    await a.send("first question");
    a.snap("in-flight");
    await a.stop();
    a.snap("stopped");
    await a.send("next question");
    a.snap("after-new-send");
  };

  SCENARIOS.stop_then_retry = async function (a) {
    a.respondWith({ hang: true }, ok("Recovered."));
    await a.send("first question");
    await a.stop();
    a.snap("stopped");
    await a.clickAction("Retry");
    a.snap("retried");
  };

  SCENARIOS.retry_success = async function (a) {
    a.respondWith(ok("Earlier answer.", "s-1"), { status: 429, json: { error: "busy" } },
                  ok("Recovered."), ok("Third."));
    await a.send("earlier question");
    await a.send("failing question");
    a.snap("failed");
    await a.clickAction("Retry");
    a.snap("retried");
    await a.send("third question");
    a.snap("after-third");
  };

  SCENARIOS.retry_fails_again = async function (a) {
    a.respondWith(ok("Earlier answer.", "s-1"), { status: 429, json: { error: "busy" } },
                  { status: 503, json: { error: "service_unavailable" } });
    await a.send("earlier question");
    await a.send("failing question");
    await a.clickAction("Retry");
    a.snap("failed-twice");
  };

  // Newer text typed while the request is pending is never overwritten.
  SCENARIOS.newer_draft_during_request = async function (a) {
    a.respondWith({ status: 429, json: { error: "busy" }, delay: 200 });
    await a.send("original question");
    a.type("a newer draft");
    await a.wait(300);
    a.snap("failed");
  };

  // The restored text is edited, then a Retry of the old exchange fails again:
  // the edit survives and the Retry still sends the original text.
  SCENARIOS.edited_draft_then_retry = async function (a) {
    a.respondWith({ status: 429, json: { error: "busy" } },
                  { status: 503, json: { error: "service_unavailable" } });
    await a.send("original question");
    a.snap("restored");
    a.type("original question, edited");
    await a.clickAction("Retry");
    a.snap("failed-again");
  };

  // An unedited restored draft is taken back by Retry and restored again if
  // the Retry fails.
  SCENARIOS.unedited_draft_retry = async function (a) {
    a.respondWith({ status: 429, json: { error: "busy" }, delay: 100 },
                  { status: 503, json: { error: "service_unavailable" }, delay: 100 });
    await a.send("original question");
    await a.wait(150);
    await a.clickAction("Retry");
    a.snap("retry-in-flight");
    await a.wait(150);
    a.snap("failed-again");
  };

  // The user deliberately clears the restored draft, then a Retry fails: the
  // cleared composer is the user's newer draft and stays empty.
  SCENARIOS.cleared_draft_then_retry = async function (a) {
    a.respondWith({ status: 429, json: { error: "busy" } },
                  { status: 503, json: { error: "service_unavailable" } });
    await a.send("original question");
    a.snap("restored");
    a.type("");
    a.snap("cleared");
    await a.clickAction("Retry");
    a.snap("failed-again");
  };

  // Regenerating a completed answer while a later exchange has failed.
  SCENARIOS.retry_completed_with_later_failure = async function (a) {
    a.respondWith(ok("Answer one.", "s-1"),
                  { status: 429, json: { error: "busy" } },
                  ok("Answer one, regenerated."),
                  ok("Answer three."));
    await a.send("question one");
    await a.send("question two");
    a.snap("failed");
    await a.clickActionInRow(0, "Retry");
    a.snap("regenerated");
    await a.send("question three");
    a.snap("after-next");
  };

  // One character over the backend's 4,000-character limit: the client sends
  // it unchanged, once, and shows the fixed message_too_long copy.
  SCENARIOS.message_too_long_4001 = async function (a) {
    a.respondWith({ status: 422, json: { error: "message_too_long" } });
    await a.send(new Array(4002).join("x"));
    a.snap("failed");
  };

  SCENARIOS.history_too_long_new_conversation = async function (a) {
    a.respondWith(ok("Earlier answer.", "s-1"),
                  { status: 422, json: { error: "history_too_long" } },
                  ok("Fresh start."));
    await a.send("earlier question");
    await a.send("one more question");
    a.snap("too-long");
    a.type("a draft to keep");
    await a.clickAction("New conversation");
    a.snap("reset");
    await a.send("fresh question");
    a.snap("after-reset-send");
  };

  SCENARIOS.success_copy_and_retry = async function (a) {
    a.respondWith(ok("Answer one.", "s-1"), ok("Answer one, again."), ok("Next."));
    await a.send("question one");
    await a.clickAction("Copy");
    await a.wait(300);
    a.snap("copied");
    await a.clickAction("Retry");
    a.snap("regenerated");
    await a.send("question two");
    a.snap("after-next");
  };

  // An accounts deployment links to the account pages and says where the plan is shown; the link
  // costs no request. Without the mark neither exists (see the plain success scenario).
  SCENARIOS.accounts_offered = async function (a) {
    a.account("loaded");
    // Phase 4C.2 frontend authentication corrections: nothing is sent before the page's first account answer.
    await settled();
    a.respondWith({ status: 403, json: { error: "reasoning_mode_not_allowed" } },
                  { status: 403, json: { error: "files_require_premium" } });
    await a.send("first question");
    a.snap("mode-refused");
    await a.send("second question");
    a.snap("files-refused");
  };
  // Phase 4C.3: the account menu and the plan follow the account answer on a deployment without Spaces.
  SCENARIOS.accounts_signed_in_menu = async function (a) {
    a.account("before");
    await settled();
    await a.wait(120);
    a.account("established");
    a.snap("idle");
  };
  SCENARIOS.success_no_account_link = async function (a) {
    a.account("loaded");
    a.snap("idle");
  };

  // Each fenced block has its own Copy control for exactly its source text;
  // inline code has none, and the answer's Copy still copies the whole reply.
  var BLOCK_COPY_REPLY = "Here:\n\n```python\ndef add(a, b):\n    return a + b\n```\n\nPlain:\n\n```\n" +
    "x < y && \"q\"\n<script>alert(1)</script>\n```\n\nInline `z` stays.";

  SCENARIOS.code_block_copy = async function (a) {
    a.respondWith(ok(BLOCK_COPY_REPLY, "s-code"));
    await a.send("show code");
    a.snap("rendered");
    var buttons = document.querySelectorAll("#thread .code-copy");
    for (var i = 0; i < buttons.length; i++) {
      buttons[i].click();
      await a.wait(60);
    }
    a.snap("blocks-copied");
    await a.clickAction("Copy");
    await a.wait(300);
    a.snap("answer-copied");
  };

  // The anonymous daily allowance is used up (with server text that must never
  // be shown).
  var DAILY_LIMIT = {
    status: 429,
    json: { error: "anonymous_daily_limit_reached", detail: SECRET, message: SECRET }
  };

  // The refused prompt is rolled back into the composer, one dialog explains
  // it, then one note stays beside the composer while sending is paused. No
  // way of submitting sends anything until the 00:00 UTC release fires.
  SCENARIOS.code_anonymous_daily_limit_reached = async function (a) {
    a.respondWith(DAILY_LIMIT, ok("Fine."));
    await a.send("first question");
    a.snap("failed");
    await a.clickDialogOk();
    a.snap("closed");
    a.clickSend();
    await a.pressEnter();
    await a.submitForm();
    a.clickSend();
    await a.wait(60);
    a.snap("blocked");
    a.type("first question, revised");
    a.snap("edited");
    var delays = a.longTimerDelays();
    await a.fireLimitReset();
    var released = a.snapshotOnly("released");
    released.longTimerDelays = delays;
    a.push(released);
    await a.send("next question");
    a.snap("after-new-send");
  };

  // A refusal after a completed exchange removes only the refused rows.
  SCENARIOS.daily_limit_after_conversation = async function (a) {
    a.respondWith(ok("Earlier answer.", "s-1"), DAILY_LIMIT);
    await a.send("earlier question");
    await a.send("second question");
    a.snap("refused");
    await a.clickDialogOk();
    a.snap("closed");
  };

  SCENARIOS.daily_limit_escape = async function (a) {
    a.respondWith(DAILY_LIMIT);
    await a.send("first question");
    a.snap("open");
    await a.cancelDialog();
    a.snap("closed");
  };

  SCENARIOS.daily_limit_backdrop = async function (a) {
    a.respondWith(DAILY_LIMIT);
    await a.send("first question");
    await a.clickDialogTitle();
    a.snap("panel-click");
    await a.clickDialogBackdrop();
    a.snap("closed");
  };

  // While paused, a second attempt neither sends nor reopens the dialog;
  // after the release a new refusal opens it once more.
  SCENARIOS.daily_limit_reopen = async function (a) {
    a.respondWith(DAILY_LIMIT, DAILY_LIMIT);
    await a.send("first question");
    await a.clickDialogOk();
    a.snap("first-closed");
    await a.send("second question");
    a.snap("blocked");
    await a.fireLimitReset();
    a.clickSend();
    await a.wait(60);
    a.snap("reopened");
    await a.cancelDialog();
    a.snap("second-closed");
  };

  SCENARIOS.daily_limit_without_show_modal = async function (a) {
    a.removeShowModal();
    a.respondWith(DAILY_LIMIT);
    await a.send("first question");
    a.snap("failed");
  };

  // The daily-limit code on any status but 429 is not the daily limit.
  SCENARIOS.daily_limit_wrong_status = function (a) {
    return failThenNewSend(
      { status: 503, json: { error: "anonymous_daily_limit_reached", detail: SECRET } }, a);
  };
  // The same for a signed-in account's own daily limit.
  SCENARIOS.account_daily_limit_wrong_status = function (a) {
    return failThenNewSend(
      { status: 503, json: { error: "daily_limit_reached", detail: SECRET } }, a);
  };

  // Fenced code in several languages, an unknown label, an unlabeled fence,
  // script-looking code, inline code and prose after the code.
  var CODE_REPLY = [
    "Here is the Python version.",
    "",
    "```python",
    "def greet(name):",
    "    # Say hello.",
    "    return f\"Hello {name}\"",
    "```",
    "",
    "```javascript",
    "const total = [1, 2, 3].reduce((sum, n) => sum + n, 0); // add them",
    "console.log(`total ${total}`);",
    "```",
    "",
    "```sql",
    "SELECT email, COUNT(*) AS n FROM users WHERE active = 1 GROUP BY email HAVING COUNT(*) > 1;",
    "```",
    "",
    "```json",
    "{\"name\": \"Ada\", \"admin\": true, \"age\": 36}",
    "```",
    "",
    "```html",
    "<script>alert(\"test\")</script>",
    "<img src=x onerror=\"window.__executed=1\">",
    "```",
    "",
    "```foobarlang",
    "some text that is not code",
    "```",
    "",
    "```",
    "unlabeled block",
    "  keeps   spacing",
    "```",
    "",
    "Inline `code` stays plain. This explanation remains normal prose outside the code block."
  ].join("\n");

  async function highlightedCode(a) {
    window.__alerts = [];
    window.alert = function (m) { window.__alerts.push(String(m)); };
    a.respondWith(ok(CODE_REPLY));
    await a.send("show me code");
    await a.wait(100);
    a.inspectCode("rendered");
    await a.clickAction("Copy");
    await a.wait(300);
  }

  SCENARIOS.syntax_highlighting = highlightedCode;
  SCENARIOS.syntax_highlighting_360x640 = highlightedCode;

  // Every required language label and its common aliases, through the real
  // rendering pipeline, plus an unknown label and an unlabeled fence.
  var LANGUAGE_FENCES = [
    ["python", "def f(x):\n    return x  # ok"], ["py", "import os"],
    ["javascript", "const x = 1;"], ["js", "let y = 'a';"],
    ["typescript", "let n: number = 1;"], ["ts", "interface A { b: string }"],
    ["html", "<p class=\"a\">hi</p>"], ["css", "a { color: red; }"],
    ["json", "{\"a\": 1}"], ["sql", "SELECT 1;"],
    ["bash", "echo \"hi\""], ["sh", "if [ -f x ]; then echo y; fi"], ["shell", "$ ls -la"],
    ["java", "public class A {}"], ["c", "int main(void) { return 0; }"],
    ["cpp", "#include <vector>"], ["c++", "std::vector<int> v;"],
    ["csharp", "public class A { }"], ["c#", "var x = \"s\";"],
    ["markdown", "# Title"], ["md", "*emphasis*"],
    ["foobarlang", "plain text"], ["", "unlabeled"]
  ];

  SCENARIOS.highlight_languages = async function (a) {
    var reply = LANGUAGE_FENCES.map(function (pair) {
      return "```" + pair[0] + "\n" + pair[1] + "\n```";
    }).join("\n\n");
    a.respondWith(ok(reply));
    await a.send("show me every language");
    await a.wait(100);
    a.inspectCode("rendered");
  };

  SCENARIOS.daily_limit_layout_360x640 = async function (a) {
    a.respondWith(DAILY_LIMIT);
    await a.send("first question");
    a.measureDialog("open");
  };

  // ---- End & erase ---------------------------------------------------------------
  var ENDED = function (state) {
    return { status: 200, json: { ended: true, kalillac_session_state: state,
                                  active_requests: 0, cancellation: "none" } };
  };

  // Enabled only when there is a conversation, a session or a draft.
  SCENARIOS.erase_enablement = async function (a) {
    a.snap("initial");
    a.type("a draft");
    a.snap("draft");
    a.type("");
    a.snap("cleared");
    a.respondWith(ok("Answer.", "s-1"));
    await a.send("question");
    a.snap("conversation");
  };

  // Cancel, Escape and the backdrop all keep the conversation and send nothing.
  SCENARIOS.erase_cancel_paths = async function (a) {
    a.respondWith(ok("Answer.", "s-1"));
    await a.send("question");
    a.type("my draft");
    await a.clickErase();
    a.snap("open");
    await a.cancelEraseButton();
    a.snap("after-cancel");
    await a.clickErase();
    await a.escapeEraseDialog();
    a.snap("after-escape");
    await a.clickErase();
    await a.clickEraseBackdrop();
    a.snap("after-backdrop");
  };

  SCENARIOS.erase_removed = async function (a) {
    a.respondWith(ok("Answer one.", "s-1"), ok("Answer two.", "s-1"), ENDED("removed"), ok("Fresh.", "s-2"));
    await a.send("question one");
    await a.send("question two");
    a.type("an unsent draft");
    await a.clickErase();
    await a.confirmErase();
    a.snap("erased");
    await a.send("a new question");
    a.snap("after-new-send");
  };

  // The completion notice leaves by itself after 48 ticks of 250 ms (12 s),
  // with a 160 ms fade, and leaves nothing behind.
  SCENARIOS.erase_notice_auto_dismiss = async function (a) {
    a.respondWith(ok("Answer.", "s-1"), ENDED("removed"));
    await a.send("question");
    await a.clickErase();
    await a.confirmErase();
    a.snap("shown");
    await a.tickReceipt(47);
    a.snap("tick-47");
    await a.tickReceipt(1);
    a.snap("tick-48");
    await a.wait(250);
    a.snap("dismissed");
  };

  // Hovering or focusing the notice pauses the countdown; it resumes with
  // the time that was left, not from the start.
  SCENARIOS.erase_notice_pause_resume = async function (a) {
    a.respondWith(ok("Answer.", "s-1"), ENDED("removed"));
    await a.send("question");
    await a.clickErase();
    await a.confirmErase();
    await a.tickReceipt(20);
    await a.hoverReceipt(true);
    await a.tickReceipt(100);
    a.snap("hovered");
    await a.hoverReceipt(false);
    await a.focusDismiss();
    await a.tickReceipt(100);
    a.snap("focused");
    await a.blurDismiss();
    await a.tickReceipt(27);
    a.snap("resumed-47");
    await a.tickReceipt(1);
    await a.wait(250);
    a.snap("dismissed");
  };

  // Dismiss closes it at once (after the fade) and hands focus to the composer.
  SCENARIOS.erase_notice_manual_dismiss = async function (a) {
    a.respondWith(ok("Answer.", "s-1"), ENDED("removed"));
    await a.send("question");
    await a.clickErase();
    await a.confirmErase();
    await a.focusDismiss();
    a.snap("focused");
    await a.clickDismiss();
    a.snap("leaving");
    await a.wait(250);
    a.snap("dismissed");
  };

  // Under reduced motion it is removed at once, without a fade.
  SCENARIOS.erase_notice_reduced_motion = async function (a) {
    a.respondWith(ok("Answer.", "s-1"), ENDED("removed"));
    await a.send("question");
    await a.clickErase();
    await a.confirmErase();
    a.forceReducedMotion();
    await a.clickDismiss();
    a.snap("dismissed");
  };

  // Focus cycles inside the dialog; Cancel returns focus to End & erase.
  SCENARIOS.erase_dialog_focus = async function (a) {
    a.respondWith(ok("Answer.", "s-1"));
    await a.send("question");
    await a.clickErase();
    a.snap("open");
    await a.tabInEraseDialog(true);
    a.snap("shift-tab-from-cancel");
    await a.tabInEraseDialog(false);
    a.snap("tab-from-confirm");
    await a.cancelEraseButton();
    a.snap("cancelled");
  };

  // A repeated confirmation erases, and asks the server, exactly once.
  SCENARIOS.erase_confirm_once = async function (a) {
    a.respondWith(ok("Answer.", "s-1"), ENDED("removed"), ENDED("removed"));
    await a.send("question");
    await a.clickErase();
    $("erase-dialog-confirm").click();
    $("erase-dialog-confirm").click();
    $("erase-dialog-confirm").dispatchEvent(new KeyboardEvent("keydown", { key: "Enter", bubbles: true }));
    $("erase-dialog-confirm").click();
    await a.wait(120);
    a.snap("erased");
  };

  SCENARIOS.erase_not_found = async function (a) {
    a.respondWith(ok("Answer.", "s-1"), ENDED("not_found"));
    await a.send("question");
    await a.clickErase();
    await a.confirmErase();
    a.snap("erased");
  };

  // The server cannot confirm removal: the device is still cleared, the
  // receipt says so, and Retry erase asks again with the same opaque id.
  SCENARIOS.erase_failure_then_retry = async function (a) {
    a.respondWith(ok("Answer.", "s-1"), { status: 503, json: { error: "service_unavailable", detail: SECRET } },
                  ENDED("removed"));
    await a.send("question");
    await a.clickErase();
    await a.confirmErase();
    a.snap("failed");
    await a.clickRetryErase();
    a.snap("retried");
  };

  SCENARIOS.erase_network_failure = async function (a) {
    a.respondWith(ok("Answer.", "s-1"), { reject: "Failed to fetch " + SECRET },
                  { status: 200, json: { ended: true, kalillac_session_state: "bogus" } });
    await a.send("question");
    await a.clickErase();
    await a.confirmErase();
    a.snap("failed");
    await a.clickRetryErase();
    a.snap("still-failed");
  };

  // Erasing while a reply is in flight: the browser request is aborted, a
  // separate erase request is sent, and nothing from the old exchange returns.
  SCENARIOS.erase_in_flight = async function (a) {
    a.respondWith(ok("Answer.", "s-1"), { hang: true }, ENDED("removed"));
    await a.send("question one");
    await a.send("question two");
    a.snap("in-flight");
    await a.clickErase();
    await a.confirmErase();
    await a.wait(60);
    a.snap("erased");
  };

  // No session id ever reached the page: clear locally, call nothing.
  SCENARIOS.erase_without_session = async function (a) {
    a.type("only a draft");
    await a.clickErase();
    await a.confirmErase();
    a.snap("erased");
  };

  SCENARIOS.erase_first_message_in_flight = async function (a) {
    a.respondWith({ hang: true });
    await a.send("first question");
    await a.clickErase();
    await a.confirmErase();
    await a.wait(60);
    a.snap("erased");
  };

  var ERASE_FAILED = { status: 503, json: { error: "service_unavailable" } };

  // Two overlapping erase rounds, the newer completing first: erase A stays
  // pending, B is begun and erased, B is removed, then A fails. Retry erase is
  // offered for A alone, and its success settles the round.
  SCENARIOS.erase_overlap_newer_first = async function (a) {
    a.respondWith(ok("Answer A.", "s-A"), { defer: "A" }, ok("Answer B.", "s-B"), { defer: "B" },
                  ENDED("not_found"));
    await a.send("question A");
    await a.clickErase();
    await a.confirmErase();
    a.snap("a-pending");
    await a.send("question B");
    await a.clickErase();
    await a.confirmErase();
    a.snap("both-pending");
    await a.settle("B", ENDED("removed"));
    a.snap("b-removed-a-pending");
    await a.settle("A", ERASE_FAILED);
    a.snap("a-failed");
    await a.clickRetryErase();
    a.snap("a-retried");
    // The settled round is forgotten: a later local-only erase is just that.
    a.type("a draft only");
    await a.clickErase();
    await a.confirmErase();
    a.snap("later-local-erase");
  };

  // The inverse order: A fails while B is still pending; nothing is decided
  // until B settles too.
  SCENARIOS.erase_overlap_older_first = async function (a) {
    a.respondWith(ok("Answer A.", "s-A"), { defer: "A" }, ok("Answer B.", "s-B"), { defer: "B" },
                  ENDED("not_found"));
    await a.send("question A");
    await a.clickErase();
    await a.confirmErase();
    await a.send("question B");
    await a.clickErase();
    await a.confirmErase();
    await a.settle("A", ERASE_FAILED);
    a.snap("a-failed-b-pending");
    await a.settle("B", ENDED("removed"));
    a.snap("b-removed");
    await a.clickRetryErase();
    a.snap("a-retried");
  };

  // Every id not found: the round reports "not found", never "removed".
  SCENARIOS.erase_overlap_all_not_found = async function (a) {
    a.respondWith(ok("Answer A.", "s-A"), { defer: "A" }, ok("Answer B.", "s-B"), { defer: "B" });
    await a.send("question A");
    await a.clickErase();
    await a.confirmErase();
    await a.send("question B");
    await a.clickErase();
    await a.confirmErase();
    await a.settle("B", ENDED("not_found"));
    await a.settle("A", ENDED("not_found"));
    a.snap("settled");
  };

  // The erase request times out: it is aborted and offers Retry erase. A late
  // answer to the timed-out attempt cannot change the outcome of the retry.
  SCENARIOS.erase_timeout_then_retry = async function (a) {
    a.respondWith(ok("Answer.", "s-1"), { defer: "first", ignoreAbort: true }, { defer: "second" },
                  ENDED("not_found"));
    await a.send("question");
    await a.clickErase();
    await a.confirmErase();
    a.snap("pending");
    await a.fireEraseTimeouts();
    a.snap("timed-out");
    await a.clickRetryErase();
    a.snap("retry-pending");
    await a.settle("first", ENDED("removed"));         // stale: the timed-out attempt
    a.snap("stale-answer");
    await a.settle("second", ERASE_FAILED);
    a.snap("retry-failed");
    await a.clickRetryErase();
    a.snap("final");
  };

  // A reply carrying files shows them as download links; malformed entries are dropped.
  var GOOD_FILE = { id: "AbCdEfGhIjKlMnOpQrStUv", filename: "launch-plan.pptx", size: 233472,
                    media_type: "application/vnd.openxmlformats-officedocument.presentationml.presentation" };
  SCENARIOS.files_in_reply = async function (a) {
    a.respondWith({ status: 200, json: { reply: "Here is the deck.", session_id: "s-1", files: [
      GOOD_FILE,
      { id: "../../api/account/logout", filename: "x.pdf", size: 1, media_type: "application/pdf" },
      { id: "AAAAAAAAAAAAAAAAAAAAAA", filename: "<img src=x onerror=alert(1)>.pdf", size: 2048,
        media_type: "application/pdf" },
      { id: "BBBBBBBBBBBBBBBBBBBBBB", filename: "", size: 1, media_type: "application/pdf" },
      "not an object"
    ] } });
    await a.send("make a deck");
    a.snap("reply-page");
    a.files("reply");
  };

  // A files deployment and an account with access: attach, then send the attachment with a message.
  SCENARIOS.files_offered = async function (a) {
    await a.wait(60);
    a.files("offered");
    a.respondWith({ status: 201, json: { file: { id: "CcCcCcCcCcCcCcCcCcCcCc", filename: "budget.xlsx", size: 9000,
                                                 media_type: "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet" } } },
                  { status: 200, json: { reply: "Updated.", session_id: "s-1", files: [GOOD_FILE] } });
    await a.chooseFile("budget.xlsx", "PK fake workbook");
    a.files("attached");
    await a.send("raise the rent line by 5%");
    a.snap("sent-page");
    a.files("sent");
  };

  // A ready file: its card (type, name, state, remove), the next step under it, focus back in the composer.
  // Choosing the file sends nothing; Summarize sends one explicit request and leaves the draft alone.
  function card(a, label) {
    var hint = $("attach-hint");
    a.push({
      label: label,
      cards: Array.prototype.map.call(document.querySelectorAll("#attachments .attachment"), function (li) {
        return { name: text(li.querySelector(".attachment-name")), state: text(li.querySelector(".attachment-state")),
                 icon: !!li.querySelector(".attachment-icon svg"),
                 remove: li.querySelector(".attachment-remove").getAttribute("aria-label") };
      }),
      hint: hint && !hint.hidden ? [text(hint.firstChild), text(hint.lastChild)] : null,
      focused: document.activeElement && document.activeElement.id,
      draft: $("composer-input").value,
      requestCount: requests.length
    });
  }
  SCENARIOS.files_summarize = async function (a) {
    await a.wait(60);
    a.respondWith({ status: 201, json: { file: { id: "CcCcCcCcCcCcCcCcCcCcCc", filename: "Q3 report.pdf", size: 9000,
                                                 media_type: "application/pdf" } } },
                  ok("A summary.", "s-1"));
    await a.chooseFile("Q3 report.pdf", "%PDF-1.7 synthetic");
    await a.wait(40);
    card(a, "ready");
    $("composer-input").value = "my unsent draft";
    $("attach-summarize").click();
    await a.wait(120);
    card(a, "summarized");
    a.snap("summarized-page");
  };

  // Images on: an image is attached, its stored clean copy is previewed, and it goes with the message.
  SCENARIOS.images_attach_send = async function (a) {
    await a.wait(60);
    a.files("offered");
    a.respondWith({ status: 201, json: { file: { id: "DdDdDdDdDdDdDdDdDdDdDd", filename: "receipt.jpg", size: 4000,
                                                 media_type: "image/jpeg" } } },
                  { status: 200, contentType: "image/jpeg", body: "synthetic-jpeg" },
                  ok("It is a receipt for 3 items.", "s-1"));
    await a.chooseFile("receipt.jpeg", "\xff\xd8\xff synthetic");
    await a.wait(80);
    a.files("attached");
    await a.send("what is this?");
    a.snap("sent-page");
    a.files("sent");
  };

  // Images on: a refused image shows one fixed line and attaches nothing; the next success clears it.
  SCENARIOS.images_refused = async function (a) {
    await a.wait(60);
    a.respondWith({ status: 422, json: { error: "animated_image_unsupported", detail: SECRET } });
    await a.chooseFile("dance.gif", "GIF89a synthetic");
    a.snap("refused-page");
    a.files("refused");
    a.respondWith({ status: 422, json: { error: "something_new", detail: SECRET } });
    await a.chooseFile("odd.png", "\x89PNG synthetic");
    a.files("unknown-code");
    a.respondWith({ status: 201, json: { file: { id: "EeEeEeEeEeEeEeEeEeEeEe", filename: "notes.txt", size: 10,
                                                 media_type: "text/plain; charset=utf-8" } } });
    await a.chooseFile("notes.txt", "hello");
    a.files("accepted");
  };

  // A held-back edit: the reply offers a confirmation; confirming sends one fixed message with the
  // confirmation id and the file, keeps the composer's draft, and cannot be pressed twice.
  SCENARIOS.files_edit_confirm = async function (a) {
    await a.wait(60);
    a.respondWith(
      { status: 200, json: { reply: "The total would no longer add up, so I held that edit back.", session_id: "s-1",
                             files: [], confirmations: [{ id: "conf_1-x", file_id: "CcCcCcCcCcCcCcCcCcCcCc" },
                                                        { id: "<b>bad</b>", file_id: "CcCcCcCcCcCcCcCcCcCcCc" }] } },
      { status: 200, json: { reply: "Applied.", session_id: "s-1", files: [GOOD_FILE] } });
    await a.send("set the rent to 900");
    $("composer-input").value = "my unsent draft";
    var buttons = document.querySelectorAll(".edit-confirm-btn");
    steps.push({ label: "offered", buttons: buttons.length, text: text(document.querySelector(".edit-confirm")) });
    buttons[0].click();
    buttons[0].click();
    await a.wait(120);
    a.snap("confirmed-page");
    steps.push({ label: "confirmed", draft: $("composer-input").value,
                 disabled: Array.prototype.map.call(document.querySelectorAll(".edit-confirm-btn"),
                                                    function (b) { return b.disabled; }) });
  };

  // The file menu: what it shows, for whom, and what choosing in it does.
  function fileMenuSnap(label) {
    var plus = $("attach-btn"), menu = $("file-menu"), chip = $("file-format"), note = $("file-menu-note");
    var focused = document.activeElement;
    return {
      label: label,
      plusShown: !!plus && !plus.hidden,
      plusLabel: plus ? plus.getAttribute("aria-label") : null,
      expanded: plus ? plus.getAttribute("aria-expanded") : null,
      access: plus ? plus.getAttribute("data-access") : null,
      menuOpen: !!menu && !menu.hidden,
      note: note && !note.hidden ? text($("file-menu-note-text")) : null,
      noteLinks: note && !note.hidden ? Array.prototype.map.call(note.querySelectorAll("a, button"), function (l) {
        return [text(l), l.getAttribute("href"), l.getAttribute("target")];
      }) : null,
      items: menu ? Array.prototype.map.call(menu.querySelectorAll(".file-menu-item"), function (item) {
        return [text(item.querySelector(".file-menu-title")), text(item.querySelector(".file-menu-desc")),
                item.getAttribute("aria-disabled") === "true", !!item.querySelector(".file-menu-icon svg")];
      }) : null,
      chip: chip && !chip.hidden ? text($("file-format-name")) : null,
      placeholder: $("composer-input").getAttribute("placeholder"),
      focused: focused ? (focused.id || focused.getAttribute("data-format") || focused.getAttribute("data-action")
                          || text(focused)) : null,
      formats: Array.prototype.map.call(document.querySelectorAll("#thread .msg-format"), text),
      notices: Array.prototype.map.call(document.querySelectorAll("#thread .file-notice"), function (n) {
        return [n.getAttribute("data-notice"), text(n), Array.prototype.map.call(n.querySelectorAll("a"), function (l) {
          return [text(l), l.getAttribute("href"), l.getAttribute("target")];
        })];
      }),
      requestCount: requests.length
    };
  }
  function pressKey(target, key) {
    target.dispatchEvent(new KeyboardEvent("keydown", { key: key, bubbles: true, cancelable: true }));
  }

  // A Premium account: open the menu, move with the keys, close with Escape, choose Word, send, and upload.
  SCENARIOS.files_offered_menu = async function (a) {
    await a.wait(60);
    a.push(fileMenuSnap("closed"));
    $("attach-btn").click();
    await a.wait(20);
    a.push(fileMenuSnap("open"));
    pressKey(document.activeElement, "ArrowDown");
    a.push(fileMenuSnap("arrow-down"));
    pressKey(document.activeElement, "Escape");
    await a.wait(20);
    a.push(fileMenuSnap("escaped"));
    $("attach-btn").click();
    await a.wait(20);
    document.querySelector('.file-menu-item[data-format="docx"]').click();
    await a.wait(20);
    a.push(fileMenuSnap("chosen"));
    a.respondWith({ status: 200, json: { reply: "Here is your guide.", session_id: "s-1", files: [GOOD_FILE] } },
                  ok("An ordinary answer.", "s-1"));
    await a.send("A short guide to caring for houseplants");
    a.push(fileMenuSnap("sent"));
    a.snap("sent-page");
    await a.send("Thanks");                       // The next message is an ordinary one again.
    a.push(fileMenuSnap("next"));
    var chooser = 0;
    $("attach-input").click = function () { chooser += 1; };
    $("attach-btn").click();
    await a.wait(20);
    document.querySelector('.file-menu-item[data-action="upload"]').click();
    await a.wait(20);
    a.push({ label: "upload", chooser: chooser, menuOpen: !$("file-menu").hidden });
  };

  // A signed-in Free account: the + explains that files are part of Premium, and nothing can be chosen or uploaded.
  // A typed request for a file gets the ordinary answer and the server's fixed notice.
  SCENARIOS.files_offered_menu_free = async function (a) {
    await a.wait(60);
    var chooser = 0;
    $("attach-input").click = function () { chooser += 1; };
    $("attach-btn").click();
    await a.wait(20);
    a.push(fileMenuSnap("open"));
    document.querySelector('.file-menu-item[data-format="docx"]').click();
    document.querySelector('.file-menu-item[data-action="upload"]').click();
    await a.wait(20);
    var locked = fileMenuSnap("locked-click");
    locked.chooser = chooser;
    a.push(locked);
    pressKey(document.activeElement, "Escape");
    await a.wait(20);
    a.respondWith({ status: 200, json: { reply: "Here is the plan as text.", session_id: "s-1" },
                    headers: { "X-Kalillac-File-Notice": "files_require_premium" } },
                  { status: 200, json: { reply: "Lima.", session_id: "s-1" },
                    headers: { "X-Kalillac-File-Notice": "<b>unknown</b>" } });
    await a.send("Make me a PDF of my study plan");
    await a.send("Capital of Peru?");
    a.push(fileMenuSnap("noticed"));
    a.snap("noticed-page");
  };

  // No account: the + says files need a Premium account, with Sign in (back to the chat) and About Premium.
  SCENARIOS.files_offered_menu_signed_out = async function (a) {
    await a.wait(60);
    $("attach-btn").click();
    await a.wait(20);
    a.push(fileMenuSnap("open"));
    pressKey(document.activeElement, "Escape");
    await a.wait(20);
    a.respondWith({ status: 200, json: { reply: "Here it is as text.", session_id: "s-1" },
                    headers: { "X-Kalillac-File-Notice": "files_require_sign_in" } });
    await a.send("Create a Word document about volcanoes");
    a.push(fileMenuSnap("noticed"));
    a.snap("noticed-page");
  };

  // A files deployment, but this account has no access: the + explains Premium; nothing is uploaded.
  SCENARIOS.files_offered_no_access = async function (a) {
    await a.wait(60);
    a.snap("not-offered-page");
    a.files("not-offered");
  };

  // Reasoning modes on: Balanced by default, a chosen mode goes with the message, arrows move the choice.
  SCENARIOS.reasoning_offered = async function (a) {
    await a.wait(60);                            // The server's answer: until then no mode is selectable.
    a.modes("start");
    a.respondWith(ok("Quick answer.", "s-1"), ok("Deep answer.", "s-1"));
    await a.send("first question");
    await a.clickMode("deep");
    a.modes("deep-clicked");
    await a.keyOnMode("deep", "ArrowRight");     // Wraps to Quick.
    a.modes("arrow-right");
    await a.keyOnMode("quick", "ArrowLeft");     // Back to Deep.
    a.modes("arrow-left");
    await a.send("second question");
    a.snap("sent");
  };

  // A Free account: Deep is shown as part of Premium, cannot be chosen by click or keys, and is never sent.
  SCENARIOS.reasoning_free_account = async function (a) {
    await a.wait(60);
    a.modes("start");
    await a.clickMode("deep");
    a.modes("deep-clicked");
    await a.keyOnMode("balanced", "ArrowRight");   // Skips Deep, wraps to Quick.
    a.modes("arrow-right");
    await a.keyOnMode("quick", "ArrowLeft");       // Skips Deep, back to Balanced.
    a.modes("arrow-left");
    a.respondWith(ok("Answer.", "s-1"));
    await a.send("question");
    a.snap("sent");
  };

  // Learn more, beside the Premium note: a modal dialog with fixed copy; Escape and Close both close it and
  // return focus to Learn more; choosing nothing changes the selected mode. With accounts on it also links
  // to the plan, in a new tab.
  function modesDialogState(label) {
    var dialog = $("modes-dialog");
    var modal = false;
    try { modal = dialog.open && dialog.matches(":modal"); } catch (e) { modal = null; }
    var explore = $("modes-explore");
    var rect = dialog.getBoundingClientRect();
    steps.push({
      label: label, open: dialog.open, modal: modal,
      labelledBy: dialog.getAttribute("aria-labelledby"), title: text($("modes-dialog-title")),
      terms: Array.prototype.map.call(dialog.querySelectorAll("dt"), function (e) { return text(e); }),
      tags: Array.prototype.map.call(dialog.querySelectorAll("[data-mode-tag]"), function (e) {
        return [e.getAttribute("data-mode-tag"), e.hidden ? null : text(e).trim(), e.classList.contains("is-unoffered")];
      }),
      descriptions: Array.prototype.map.call(dialog.querySelectorAll("dd"), function (e) { return text(e); }),
      note: text($("modes-dialog-note")),
      explore: explore && !explore.hidden && explore.offsetParent !== null
        ? [text(explore), explore.getAttribute("href"), explore.getAttribute("target"), explore.getAttribute("rel")] : null,
      focused: document.activeElement ? document.activeElement.id : null,
      checked: Array.prototype.map.call($("mode-picker").querySelectorAll('[aria-checked="true"]'),
                                        function (o) { return o.getAttribute("data-mode"); }),
      inView: !dialog.open || (rect.top >= -0.5 && rect.bottom <= window.innerHeight + 0.5 &&
                               rect.left >= -0.5 && rect.right <= window.innerWidth + 0.5),
      overflow: document.documentElement.scrollWidth - window.innerWidth,
      small: Array.prototype.filter.call(dialog.querySelectorAll("a, button"), function (e) {
        return e.offsetParent !== null && e.getBoundingClientRect().height < 44;
      }).map(text),
      requestCount: requests.length
    });
  }
  async function learnMore(a) {
    await a.wait(60);
    await a.clickMode("deep");
    a.modes("deep-clicked");
    modesDialogState("before");
    $("mode-learn").focus();
    $("mode-learn").click();
    await a.wait(40);
    modesDialogState("opened");
    // Escape, as the browser delivers it to a modal dialog (a cancel event, then it closes).
    var dialog = $("modes-dialog");
    if (dialog.dispatchEvent(new Event("cancel", { cancelable: true }))) dialog.close();
    await a.wait(40);
    modesDialogState("escaped");
    $("mode-learn").click();
    await a.wait(40);
    $("modes-close").click();
    await a.wait(40);
    modesDialogState("closed");
    a.respondWith(ok("Answer.", "s-1"));
    await a.send("question");
    a.snap("sent");
  }
  SCENARIOS.reasoning_learn_more = learnMore;
  SCENARIOS.reasoning_learn_more_accounts = learnMore;
  SCENARIOS.reasoning_learn_more_360x640 = learnMore;

  // A chat reply of session_ended forgets the ended session id.
  SCENARIOS.session_ended_reply = async function (a) {
    a.respondWith(ok("Answer.", "s-1"), { status: 409, json: { error: "session_ended" } }, ok("Fresh.", "s-2"));
    await a.send("question one");
    await a.send("question two");
    a.snap("ended");
    await a.send("question three");
    a.snap("after-new-send");
  };

  // ---- Spaces -----------------------------------------------------------------------
  var SPACE_A = "11111111-1111-4111-8111-111111111111";
  var SPACE_B = "22222222-2222-4222-8222-222222222222";
  var CONV_A = "33333333-3333-4333-8333-333333333333";
  var CONV_B = "44444444-4444-4444-8444-444444444444";
  var AT = "2026-10-30T12:00:00Z";

  function spacesList(items) { return { status: 200, json: { spaces: items, next_cursor: null } }; }
  function conversationsList(items) { return { status: 200, json: { conversations: items, next_cursor: null } }; }
  function savedMessage(seq, role, content) {
    return { id: "55555555-5555-4555-8555-55555555555" + seq, seq: seq, role: role, content: content, created_at: AT };
  }
  function savedExchange(content) {
    return { status: 200, json: { user_message: savedMessage(3, "user", "x"),
                                  assistant_message: savedMessage(4, "assistant", content),
                                  conversation: { id: CONV_A } } };
  }
  function openResearchPlan(a) {
    a.respondWith(
      spacesList([{ id: SPACE_A, name: "Research", conversation_count: 1, updated_at: AT },
                  { id: "../../api/chat", name: "Not an id", conversation_count: 0, updated_at: AT },
                  { id: SPACE_B, name: "<img src=x onerror=alert(1)>", conversation_count: 0, updated_at: AT }]),
      conversationsList([{ id: CONV_A, title: "Plan", message_count: 2, last_message_at: AT, updated_at: AT }]),
      { status: 200, json: { conversation: { id: CONV_A, title: "Plan" }, next_before_seq: null, messages: [
        savedMessage(1, "user", "Earlier question"),
        savedMessage(2, "assistant", "Earlier **answer** <script>alert(1)</script>")] } });
  }

  // Where the customer is and what the header offers: the address (beyond ?scenario=), the account menu,
  // and which Spaces items are marked as open now.
  function where(a, label) {
    var menu = document.querySelector(".app-header .account-menu");
    var list = $("account-menu-list");
    var dialog = $("spaces-dialog");
    a.push({
      label: label,
      address: location.search.replace(/^\?scenario=[a-z0-9_]+/, ""),
      plainLinks: document.querySelectorAll(".app-header a.account-link").length,
      menuButton: menu ? text($("account-menu-btn")) : null,
      expanded: menu ? $("account-menu-btn").getAttribute("aria-expanded") : null,
      listShown: !!list && !list.hidden,
      items: list ? Array.prototype.map.call(list.querySelectorAll(".account-menu-item"), function (e) {
        return [text(e), e.getAttribute("href")];
      }) : [],
      open: Array.prototype.map.call(document.querySelectorAll("#spaces-list .spaces-item.is-open"), function (b) {
        return [b.textContent, b.getAttribute("aria-current")];
      }),
      dialogOpen: !!(dialog && dialog.open),
      barShown: !$("space-bar").hidden,
      plan: text($("app-plan")),
      requestCount: requests.length
    });
  }

  SCENARIOS.spaces_signed_out_accounts = async function (a) {
    await a.wait(60);
    where(a, "loaded");
    a.snap("idle");
  };

  SCENARIOS.spaces_account_menu = async function (a) {
    await a.wait(60);
    where(a, "loaded");
    $("account-menu-btn").click();
    await a.wait(20);
    where(a, "menu-open");
    $("account-menu-btn").dispatchEvent(new KeyboardEvent("keydown", { key: "Escape", bubbles: true }));
    await a.wait(20);
    where(a, "menu-escaped");
    openResearchPlan(a);
    await a.clickSpaces();
    await a.clickSpacesItem(0);
    await a.clickSpacesItem(0);
    where(a, "opened");
    // The lists mark the open Space and conversation; choosing the open conversation goes back to it.
    a.respondWith(spacesList([{ id: SPACE_A, name: "Research", conversation_count: 1, updated_at: AT },
                              { id: SPACE_B, name: "Trip", conversation_count: 0, updated_at: AT }]),
                  conversationsList([{ id: CONV_A, title: "Plan", message_count: 2, last_message_at: AT, updated_at: AT },
                                     { id: CONV_B, title: "Other", message_count: 0, last_message_at: AT, updated_at: AT }]));
    await a.clickSpaces();
    await until(function () { return document.querySelectorAll("#spaces-list .spaces-item").length === 2; }, "relisted");
    where(a, "relisted");
    await a.clickSpacesItem(0);
    await until(function () {
      return text($("spaces-dialog-title")) === "Research" && document.querySelector("#spaces-list .spaces-item");
    }, "space view");
    where(a, "space-view");
    await a.clickSpacesItem(0);
    where(a, "returned");
    // The Space bar's Conversations opens the open Space's own list directly.
    a.respondWith(conversationsList([{ id: CONV_A, title: "Plan", message_count: 2, last_message_at: AT, updated_at: AT }]));
    $("space-conversations").click();
    await a.wait(80);
    a.spaces("bar-conversations");
    $("spaces-close").click();
    await a.wait(20);
    // New conversation: one step, in the same Space.
    a.respondWith({ status: 201, json: { conversation: { id: CONV_B, title: null } } });
    $("space-new").click();
    await a.wait(80);
    where(a, "new-conversation");
    await a.leaveSpace();
    where(a, "left");
    // Sign out: one same-origin POST; a refusal says so and leaves the page as it is.
    $("account-menu-btn").click();
    a.respondWith({ status: 503, json: { error: "unavailable" } });
    $("account-menu-sign-out").click();
    await a.wait(80);
    where(a, "sign-out-refused");
    a.snap("idle");
  };

  SCENARIOS.spaces_restore_from_address = async function (a) {
    a.respondWith(spaceRecord("Research", "", 1),
      { status: 200, json: { conversation: { id: CONV_A, title: "Plan" }, next_before_seq: null, messages: [
        savedMessage(1, "user", "Earlier question"), savedMessage(2, "assistant", "Earlier answer")] } });
    await a.wait(120);
    where(a, "restored");
    a.spaces("restored-bar");
    a.snap("restored-view");
  };

  SCENARIOS.spaces_restore_refused = async function (a) {
    a.respondWith({ status: 404, json: { error: "not_found" } });
    await a.wait(120);
    where(a, "refused");
    a.snap("refused-view");
  };

  SCENARIOS.spaces_list_from_address = async function (a) {
    a.respondWith(spacesList([{ id: SPACE_A, name: "Research", conversation_count: 1, updated_at: AT }]));
    await a.wait(120);
    where(a, "listed");
    a.spaces("listed-dialog");
    a.snap("idle");
  };

  // Spaces conversation integrity (2026-12-05): New conversation always creates a distinct conversation. Beside the
  // Space's empty one the dialog's New conversation creates (it is not reused), New conversation on an empty
  // conversation creates another, and a saved exchange's (automatic) title reaches the Space bar.
  SCENARIOS.spaces_new_beside_empty = async function (a) {
    await a.wait(60);
    a.respondWith(spacesList([{ id: SPACE_A, name: "Research", conversation_count: 1, updated_at: AT }]),
                  conversationsList([{ id: CONV_A, title: "New conversation", message_count: 0, last_message_at: null,
                                      updated_at: AT }]));
    await a.clickSpaces();
    await a.clickSpacesItem(0);
    await until(function () { return document.querySelector("#spaces-list .spaces-item"); }, "conversations");
    a.push({ label: "space-view", submit: text($("spaces-new-submit")), hintShown: !$("spaces-dialog-hint").hidden,
             placeholder: $("spaces-new-name").placeholder, requestCount: requests.length });
    a.respondWith(createdConversation(CONV_B, "New conversation"));
    await a.createInSpaces("");
    await until(function () { return !$("space-bar").hidden; }, "created conversation opened");
    a.spaces("created");
    var before = requests.length;
    a.respondWith(createdConversation(CONV_NEW, "New conversation"));
    $("space-new").click();
    await a.wait(60);
    a.push({ label: "new-on-empty", added: requests.slice(before).map(function (r) {
      return (r.method || "GET") + " " + r.url; }), focused: document.activeElement.id });
    a.respondWith({ status: 200, json: { user_message: savedMessage(1, "user", "x"),
                                         assistant_message: savedMessage(2, "assistant", "Saved reply."),
                                         conversation: { id: CONV_NEW, title: "Plan the product launch" } } });
    await a.send("Plan the product launch");
    await a.wait(60);
    a.spaces("titled");
    a.snap("idle");
  };

  // The account may use Spaces: open a saved conversation, send in it, leave it.
  // Phase 4B: a temporary conversation is on screen when a Space conversation is chosen (an existing one, or a new
  // one). The page asks first, with Cancel focused; Cancel keeps the conversation and the draft and asks the server
  // nothing; confirming opens the Space conversation, and the draft stays in the message box.
  function leaveState(a, label) {
    var dialog = $("leave-dialog");
    a.push({ label: label, leaveOpen: !!(dialog && dialog.open),
             focus: document.activeElement ? document.activeElement.id || null : null,
             spacesOpen: !!$("spaces-dialog").open, barShown: !$("space-bar").hidden,
             users: Array.prototype.map.call(document.querySelectorAll("#thread .msg-user .bubble"), text),
             composer: $("composer-input").value, requestCount: requests.length });
  }
  SCENARIOS.spaces_leave_temporary = async function (a) {
    await a.wait(60);
    a.respondWith(ok("A temporary answer.", "s-1"));
    await a.send("A temporary question");
    await a.wait(80);
    a.type("An unsent draft");
    openResearchPlan(a);
    await a.clickSpaces();
    await a.clickSpacesItem(0);
    await a.clickSpacesItem(0);
    leaveState(a, "asked");
    $("leave-dialog-cancel").click();
    await a.wait(60);
    leaveState(a, "kept");
    await a.createInSpaces("");
    leaveState(a, "asked-new");
    $("leave-dialog-cancel").click();
    await a.wait(60);
    leaveState(a, "kept-new");
    await a.clickSpacesItem(0);
    $("leave-dialog-confirm").click();
    // The Space conversation is read from the (scripted) server first: wait for it, not for a fixed pause.
    await until(function () { return !$("space-bar").hidden; }, "space conversation opened");
    await a.wait(60);
    leaveState(a, "opened");
    a.snap("opened");
  };

  // Phase 4B corrections: what the confirmation says about the message box, checked. A temporary conversation, an
  // attached file, a chosen format and a typed draft: Cancel keeps all four; confirming keeps the typed draft and
  // clears the attachment and the format from the message box, and no file is deleted (no DELETE request).
  function composerState(a, label) {
    var chip = document.getElementById("file-format");
    a.push({ label: label, leaveOpen: !!$("leave-dialog").open, barShown: !$("space-bar").hidden,
             spacesOpen: !!$("spaces-dialog").open,
             users: Array.prototype.map.call(document.querySelectorAll("#thread .msg-user .bubble"), text),
             attachments: Array.prototype.map.call(document.querySelectorAll("#attachments .attachment-name"), text),
             format: chip && !chip.hidden ? text(chip) : null,
             draft: $("composer-input").value,
             dialogText: text($("leave-dialog-text")),
             requests: requests.map(function (r) { return (r.method || "GET") + " " + r.url; }) });
  }
  SCENARIOS.spaces_files_leave_temporary = async function (a) {
    await a.wait(80);
    a.respondWith(ok("A temporary answer.", "s-1"));
    await a.send("A temporary question");
    await a.wait(80);
    a.respondWith({ status: 201, json: { file: { id: "CcCcCcCcCcCcCcCcCcCcCc", filename: "budget.xlsx", size: 9000,
                                                 media_type: "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet" } } });
    await a.chooseFile("budget.xlsx", "PK fake workbook");
    await until(function () { return document.querySelector("#attachments .attachment-name"); }, "attached");
    $("attach-btn").click();
    await a.wait(30);
    document.querySelector('.file-menu-item[data-format="docx"]').click();
    await a.wait(30);
    a.type("An unsent draft");
    composerState(a, "before");
    openResearchPlan(a);
    await a.clickSpaces();
    await a.clickSpacesItem(0);
    await a.clickSpacesItem(0);
    composerState(a, "asked");
    $("leave-dialog-cancel").click();
    await a.wait(60);
    composerState(a, "kept");
    await a.clickSpacesItem(0);
    $("leave-dialog-confirm").click();
    await until(function () { return !$("space-bar").hidden; }, "space conversation opened");
    await a.wait(60);
    composerState(a, "opened");
    a.snap("opened");
  };

  // ---- Phase 4B final corrections: Spaces transitions are serialized; composer selections are protected ----------

  // What the transition machinery shows: the dialogs, the Space bar, the busy marks, and every request so far.
  function transitionState(a, label) {
    var chip = document.getElementById("file-format");
    a.push({ label: label, leaveOpen: !!$("leave-dialog").open, spacesOpen: !!$("spaces-dialog").open,
             barShown: !$("space-bar").hidden, barText: text($("space-bar")),
             busy: $("spaces-dialog").getAttribute("aria-busy"),
             startMarked: $("spaces-new-submit").getAttribute("aria-disabled"),
             itemsMarked: Array.prototype.filter.call(document.querySelectorAll("#spaces-list .spaces-item"),
               function (b) { return b.getAttribute("aria-disabled") === "true"; }).length,
             status: text($("spaces-status")),
             users: Array.prototype.map.call(document.querySelectorAll("#thread .msg-user .bubble"), text),
             failedRows: document.querySelectorAll("#thread .msg-assistant .msg-error, #thread .failure-action, #thread .msg-assistant [data-outcome]").length,
             attachments: Array.prototype.map.call(document.querySelectorAll("#attachments .attachment-name"), text),
             format: chip && !chip.hidden ? text(chip) : null,
             draft: $("composer-input").value,
             dialogTitle: text($("leave-dialog-title")), dialogText: text($("leave-dialog-text")),
             requests: requests.map(function (r) { return (r.method || "GET") + " " + r.url; }) });
  }
  function escapeDialog(id) {
    // What the browser does on Escape: a cancel event, then (unless prevented) the dialog closes.
    var dialog = $(id), event = new Event("cancel", { cancelable: true });
    dialog.dispatchEvent(event);
    if (!event.defaultPrevented && dialog.open) dialog.close();
    return wait(60);
  }
  function twoConversations(a, empty) {
    a.respondWith(
      spacesList([{ id: SPACE_A, name: "Research", conversation_count: 2, updated_at: AT }]),
      conversationsList(empty ? [] : [
        { id: CONV_A, title: "Plan", message_count: 2, last_message_at: AT, updated_at: AT },
        { id: CONV_B, title: "Budget", message_count: 2, last_message_at: AT, updated_at: AT }]));
  }
  function conversationAnswer(id, title, words) {
    return { status: 200, json: { conversation: { id: id, title: title }, next_before_seq: null, messages: [
      savedMessage(1, "user", words + " question"), savedMessage(2, "assistant", words + " answer")] } };
  }
  function createdAnswer() {
    return { status: 201, json: { conversation: { id: CONV_B, title: null, version: 1, message_count: 0 } } };
  }
  async function toResearch(a, empty) {
    twoConversations(a, empty);
    await a.clickSpaces();
    await a.clickSpacesItem(0);
    await until(function () { return text($("spaces-dialog-title")) === "Research"; }, "Research listed");
    await a.wait(40);
  }
  function startNew() { $("spaces-new-name").value = ""; $("spaces-new").requestSubmit(); return wait(20); }

  // 1. Rapid repeated Start (nothing temporary on screen): one creation request; the second Start is refused.
  SCENARIOS.spaces_start_twice = async function (a) {
    await a.wait(60);
    await toResearch(a, true);
    a.respondWith({ defer: "create" });
    await startNew();
    await startNew();
    await startNew();
    transitionState(a, "pending");
    await a.settle("create", createdAnswer());
    await until(function () { return !$("space-bar").hidden; }, "entered");
    transitionState(a, "entered");
    a.snap("entered");
  };

  // 2. Repeated confirmation while the creation is pending: the confirmation is not offered again, and the confirm
  // button does nothing once its dialog has closed.
  SCENARIOS.spaces_confirm_twice_while_creating = async function (a) {
    await a.wait(60);
    a.respondWith(ok("A temporary answer.", "s-1"));
    await a.send("A temporary question");
    await a.wait(80);
    await toResearch(a, true);
    a.respondWith({ defer: "create" });
    await startNew();
    transitionState(a, "asked");
    $("leave-dialog-confirm").click();
    await a.wait(20);
    $("leave-dialog-confirm").click();
    await startNew();
    transitionState(a, "pending");
    await a.settle("create", createdAnswer());
    await until(function () { return !$("space-bar").hidden; }, "entered");
    transitionState(a, "entered");
    a.snap("entered");
  };

  // 3. Choosing another conversation while one is opening: refused (serialized), so only A is read and entered.
  SCENARIOS.spaces_other_conversation_while_opening = async function (a) {
    await a.wait(60);
    await toResearch(a, false);
    a.respondWith({ defer: "open-a" });
    await a.clickSpacesItem(0);
    await a.clickSpacesItem(1);
    await a.clickSpacesItem(0);
    transitionState(a, "pending");
    await a.settle("open-a", conversationAnswer(CONV_A, "Plan", "Plan"));
    await until(function () { return !$("space-bar").hidden; }, "entered");
    transitionState(a, "entered");
    a.snap("entered");
  };

  // 4. A failed read: the failure is said, the temporary work stays, and the next choice works.
  SCENARIOS.spaces_open_fails = async function (a) {
    await a.wait(60);
    a.respondWith(ok("A temporary answer.", "s-1"));
    await a.send("A temporary question");
    await a.wait(80);
    a.type("An unsent draft");
    await toResearch(a, false);
    a.respondWith({ status: 500, json: { error: "internal_error" } });
    await a.clickSpacesItem(1);
    $("leave-dialog-confirm").click();
    await a.wait(120);
    transitionState(a, "failed");
    a.respondWith(conversationAnswer(CONV_A, "Plan", "Plan"));
    await a.clickSpacesItem(0);
    $("leave-dialog-confirm").click();
    await until(function () { return !$("space-bar").hidden; }, "entered");
    transitionState(a, "entered");
    a.snap("entered");
  };

  // 5. A failed creation: the failure is said, the temporary work stays, and Start works again.
  SCENARIOS.spaces_create_fails = async function (a) {
    await a.wait(60);
    a.respondWith(ok("A temporary answer.", "s-1"));
    await a.send("A temporary question");
    await a.wait(80);
    a.type("An unsent draft");
    await toResearch(a, true);
    a.respondWith({ status: 500, json: { error: "internal_error" } },
                  conversationsList([{ id: CONV_A, title: "Plan", message_count: 2, last_message_at: AT, updated_at: AT },
                                     { id: CONV_B, title: "Budget", message_count: 2, last_message_at: AT, updated_at: AT }]));
    await startNew();
    $("leave-dialog-confirm").click();
    await a.wait(120);
    transitionState(a, "failed");
    a.respondWith(createdAnswer());
    await startNew();
    $("leave-dialog-confirm").click();
    await until(function () { return !$("space-bar").hidden; }, "entered");
    transitionState(a, "entered");
    a.snap("entered");
  };

  // 6. Closing the Spaces dialog while a read is pending abandons it: its answer, arriving later, enters nothing; the
  // dialog opened again can choose and enter. Escape on the confirmation is Cancel.
  SCENARIOS.spaces_close_while_opening = async function (a) {
    await a.wait(60);
    a.respondWith(ok("A temporary answer.", "s-1"));
    await a.send("A temporary question");
    await a.wait(80);
    a.type("An unsent draft");
    await toResearch(a, false);
    await a.clickSpacesItem(0);
    await escapeDialog("leave-dialog");
    transitionState(a, "escaped");
    // Rapid reopening of the confirmation, then confirming.
    await a.clickSpacesItem(0);
    $("leave-dialog-cancel").click();
    a.respondWith({ defer: "open-a" });
    await a.clickSpacesItem(0);
    $("leave-dialog-confirm").click();
    await a.wait(20);
    transitionState(a, "pending");
    await escapeDialog("spaces-dialog");
    transitionState(a, "closed");
    await a.settle("open-a", conversationAnswer(CONV_A, "Plan", "Plan"));
    await a.wait(80);
    transitionState(a, "late-answer");
    twoConversations(a, false);
    await a.clickSpaces();
    await a.clickSpacesItem(0);
    await until(function () { return text($("spaces-dialog-title")) === "Research"; }, "Research again");
    await a.wait(40);
    a.respondWith(conversationAnswer(CONV_B, "Budget", "Budget"));
    await a.clickSpacesItem(1);
    $("leave-dialog-confirm").click();
    await until(function () { return !$("space-bar").hidden; }, "entered");
    transitionState(a, "entered");
    a.snap("entered");
  };

  // ---- composer selections: what needs confirming, what the confirmation says, what Cancel and confirm do --------
  async function attach(a) {
    a.respondWith({ status: 201, json: { file: { id: "CcCcCcCcCcCcCcCcCcCcCc", filename: "budget.xlsx", size: 9000,
                                                 media_type: "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet" } } });
    await a.chooseFile("budget.xlsx", "PK fake workbook");
    await until(function () { return document.querySelector("#attachments .attachment-name"); }, "attached");
  }
  async function chooseDocx(a) {
    $("attach-btn").click();
    await a.wait(30);
    document.querySelector('.file-menu-item[data-format="docx"]').click();
    await a.wait(30);
  }
  async function openPlan(a, confirmFirst) {
    a.respondWith(conversationAnswer(CONV_A, "Plan", "Plan"));
    await a.clickSpacesItem(0);
    transitionState(a, "asked");
    if (confirmFirst) {
      $("leave-dialog-cancel").click();
      await a.wait(60);
      transitionState(a, "kept");
      await a.clickSpacesItem(0);
      $("leave-dialog-confirm").click();
    }
    await until(function () { return !$("space-bar").hidden; }, "entered");
    await a.wait(40);
    transitionState(a, "entered");
    a.snap("entered");
  }
  SCENARIOS.spaces_files_select_nothing = async function (a) {
    await a.wait(80);
    await toResearch(a, false);
    await openPlan(a, false);
  };
  SCENARIOS.spaces_files_select_draft = async function (a) {
    await a.wait(80);
    a.type("Only a draft");
    await toResearch(a, false);
    await openPlan(a, false);
  };
  SCENARIOS.spaces_files_select_attachment = async function (a) {
    await a.wait(80);
    await attach(a);
    await toResearch(a, false);
    await openPlan(a, true);
  };
  SCENARIOS.spaces_files_select_format = async function (a) {
    await a.wait(80);
    await chooseDocx(a);
    await toResearch(a, false);
    await openPlan(a, true);
  };
  SCENARIOS.spaces_files_select_everything = async function (a) {
    await a.wait(80);
    await attach(a);
    await chooseDocx(a);
    a.type("A draft with a file");
    await toResearch(a, false);
    await openPlan(a, true);
  };
  // A failed exchange is temporary work on screen too.
  SCENARIOS.spaces_failed_exchange_leave = async function (a) {
    await a.wait(60);
    a.respondWith({ status: 500, json: { error: "internal_error" } });
    await a.send("A question that fails");
    await a.wait(120);
    await toResearch(a, false);
    await openPlan(a, true);
  };

  // Phase 4C.1: the Appearance dialog. Every step leaves the choice where the next expects it, and the scenario
  // ends on System, so nothing stays stored for the scenarios after it.
  // A desktop-sized frame: the footer (and its Appearance button) is hidden in a short landscape viewport.
  SCENARIOS.appearance_dialog_1280x800 = async function (a) {
    await a.wait(60);
    var root = document.documentElement, dialog = $("appearance-dialog");
    function state(label) {
      a.push({ label: label, theme: root.getAttribute("data-theme"), choice: root.getAttribute("data-appearance"),
               stored: localStorage.getItem("kalillac.appearance"), keys: localStorage.length, open: !!dialog.open,
               role: [dialog.querySelector(".appearance-options").getAttribute("role"),
                      dialog.querySelector(".appearance-options").getAttribute("aria-labelledby")],
               checked: Array.prototype.map.call(dialog.querySelectorAll('[role="radio"]'), function (r) {
                 return [r.getAttribute("data-appearance-choice"), r.getAttribute("aria-checked"), r.tabIndex]; }),
               focus: document.activeElement ? (document.activeElement.id
                 || document.activeElement.getAttribute("data-appearance-choice")) : null,
               headerBackground: getComputedStyle(document.querySelector(".app-header")).backgroundColor,
               paper: getComputedStyle(document.body).backgroundColor, ink: getComputedStyle(document.body).color,
               panel: getComputedStyle($("composer-shell")).backgroundColor,
               colorScheme: getComputedStyle(root).colorScheme, requestCount: requests.length });
    }
    state("start");
    $("appearance-btn").click();
    await a.wait(60);
    state("opened");
    dialog.querySelector('[data-appearance-choice="dark"]').click();
    await a.wait(60);
    state("dark");
    dialog.querySelector('[data-appearance-choice="dark"]').focus();
    pressKey(document.activeElement, "ArrowLeft");
    await a.wait(60);
    state("light");
    pressKey(document.activeElement, "ArrowRight");
    pressKey(document.activeElement, "ArrowRight");
    await a.wait(60);
    state("system");
    $("appearance-close").click();
    await a.wait(80);
    state("closed");
    a.snap("end");
  };

  // Phase 4C.1 corrections: the Spaces dialog's placeholders. A placeholder is a pseudo-element, not a text node:
  // its own computed colour and opacity are read and composited over the field's own background, in Light and Dark.
  function placeholderState(label) {
    function parts(value) { return (value.match(/[\d.]+/g) || []).map(Number); }
    function lum(c) {
      var v = c.slice(0, 3).map(function (x) { x /= 255; return x <= 0.03928 ? x / 12.92 : Math.pow((x + 0.055) / 1.055, 2.4); });
      return 0.2126 * v[0] + 0.7152 * v[1] + 0.0722 * v[2];
    }
    var fields = ["spaces-new-name", "spaces-search-input", "spaces-edit-field"].map($).filter(function (el) {
      return el && el.placeholder && !el.value && el.offsetParent !== null;
    });
    steps.push({ label: label, theme: document.documentElement.getAttribute("data-theme"), fields: fields.map(function (el) {
      var p = getComputedStyle(el, "::placeholder"), colour = parts(p.color), back = null;
      for (var e = el; e && !back; e = e.parentElement) {
        var b = parts(getComputedStyle(e).backgroundColor);
        if (b.length === 3 || b[3] === 1) back = b;
      }
      var alpha = (colour.length > 3 ? colour[3] : 1) * parseFloat(p.opacity);
      var shown = [0, 1, 2].map(function (i) { return colour[i] * alpha + back[i] * (1 - alpha); });
      var hi = Math.max(lum(shown), lum(back)), lo = Math.min(lum(shown), lum(back));
      return { id: el.id, placeholder: el.placeholder, colour: p.color, opacity: parseFloat(p.opacity),
               background: back.slice(0, 3), fontSize: parseFloat(p.fontSize),
               contrast: Math.round((hi + 0.05) / (lo + 0.05) * 100) / 100 };
    }) });
  }
  // The empty workspace's greeting (Phase 4C.2): what it says, as text, where it sits, and its contrast.
  function greetingState(label) {
    function parts(value) { return (value.match(/[\d.]+/g) || []).map(Number); }
    function lum(c) {
      var v = c.slice(0, 3).map(function (x) { x /= 255; return x <= 0.03928 ? x / 12.92 : Math.pow((x + 0.055) / 1.055, 2.4); });
      return 0.2126 * v[0] + 0.7152 * v[1] + 0.0722 * v[2];
    }
    var g = $("empty-greeting"), who = g ? g.querySelector("bdi") : null, empty = $("empty");
    var state = { label: label, theme: document.documentElement.getAttribute("data-theme"), present: !!g,
                  hidden: g ? g.hidden : null, text: g ? g.textContent : null, name: who ? who.textContent : null,
                  elements: g ? g.querySelectorAll("*").length : null, emptyShown: !!(empty && empty.isConnected),
                  images: document.querySelectorAll("#empty img").length, ran: typeof window.__g,
                  pageFits: document.documentElement.scrollWidth <= window.innerWidth, meRequests: meRequests.length,
                  replacements: replacements.slice() };
    if (g && !g.hidden && empty && empty.isConnected) {
      var box = g.getBoundingClientRect(), frame = empty.getBoundingClientRect(), colour = parts(getComputedStyle(g).color), back = null;
      for (var e = g; e && !back; e = e.parentElement) {
        var b = parts(getComputedStyle(e).backgroundColor);
        if (b.length === 3 || b[3] === 1) back = b;
      }
      back = back || [255, 255, 255];
      var hi = Math.max(lum(colour), lum(back)), lo = Math.min(lum(colour), lum(back));
      state.inside = box.left >= frame.left - 0.5 && box.right <= frame.right + 0.5 && g.scrollWidth <= g.clientWidth + 1;
      state.lines = Math.round(box.height / parseFloat(getComputedStyle(g).lineHeight));
      state.contrast = Math.round((hi + 0.05) / (lo + 0.05) * 100) / 100;
      state.fontWeight = getComputedStyle(g).fontWeight;
      state.isolated = who ? getComputedStyle(who).unicodeBidi : null;
    }
    steps.push(state);
  }
  function settled() {
    return wait(120);
  }
  SCENARIOS.spaces_greeting_1280x800 = async function (a) {
    await settled();
    greetingState("named");
    await chooseAppearanceOption("dark");
    greetingState("named-dark");
    await chooseAppearanceOption("system");               // Nothing is left stored for the scenarios that follow.
    a.respondWith(ok("An answer.", "s-1"));
    await a.send("A question");
    greetingState("conversation");
    a.snap("sent");
  };
  SCENARIOS.spaces_greeting_long_360x640 = async function (a) {
    await settled();
    greetingState("long");
    a.snap("end");
  };
  SCENARIOS.spaces_greeting_long_words_360x640 = SCENARIOS.spaces_greeting_long_360x640;
  SCENARIOS.spaces_greeting_markup = async function (a) {
    await settled();
    greetingState("refused");
    a.snap("end");
  };
  SCENARIOS.spaces_greeting_override = SCENARIOS.spaces_greeting_markup;
  SCENARIOS.spaces_greeting_unavailable = SCENARIOS.spaces_greeting_markup;
  // Leaving the page (into the back/forward cache) removes the name at once; coming back into view asks again
  // (another account signed in meanwhile); after a sign-out elsewhere, no name stays and nothing more is asked.
  function leaveAndReturn() {
    window.dispatchEvent(new PageTransitionEvent("pagehide", { persisted: true }));
    var left = $("empty-greeting").hidden && $("empty-greeting").textContent === "";
    document.dispatchEvent(new Event("visibilitychange"));
    return left;
  }
  // ---- Phase 4C.2 corrections: no name outlives the tab being hidden, and only the latest answer counts ----
  async function hideAndShow(label) {
    setPageVisibility("hidden");
    greetingState(label + "-hidden");
    setPageVisibility("visible");
    greetingState(label + "-shown-at-once");
    await settled();
    greetingState(label + "-answered");
  }
  SCENARIOS.spaces_greeting_hide_return = async function (a) {
    await settled();
    greetingState("first");
    a.type("An unsent draft");
    await hideAndShow("quick-return");          // Back within a moment (well inside 15 s): asked again.
    setPageVisibility("hidden");                // Rapidly hidden and shown, twice.
    setPageVisibility("visible");
    setPageVisibility("hidden");
    setPageVisibility("visible");
    await settled();
    greetingState("rapid");
    steps.push({ label: "draft", value: $("composer-input").value });
    a.snap("end");
  };
  SCENARIOS.spaces_greeting_switched_while_hidden = async function (a) {
    await settled();
    greetingState("first");
    await hideAndShow("switched");
    a.snap("end");
  };
  SCENARIOS.spaces_greeting_unavailable_on_return = async function (a) {
    await settled();
    greetingState("first");
    await hideAndShow("unavailable");
    a.snap("end");
  };
  SCENARIOS.spaces_greeting_signed_out_on_return = async function (a) {
    await settled();
    greetingState("first");
    await hideAndShow("signed-out");
    await hideAndShow("after-sign-out");        // Signed out: nothing more is asked.
    a.snap("end");
  };
  SCENARIOS.spaces_greeting_malformed_on_return = async function (a) {
    await settled();
    greetingState("first");
    await hideAndShow("not-json");
    await hideAndShow("wrong-shape");
    await hideAndShow("html");
    a.snap("end");
  };
  // An answer asked for while shown arrives after the tab was hidden again: it shows nothing, now or later.
  SCENARIOS.spaces_greeting_late_after_hide = async function (a) {
    await settled();
    greetingState("first");
    setPageVisibility("hidden");
    setPageVisibility("visible");               // Asks (held as "late").
    setPageVisibility("hidden");
    await a.settle("late", ME_NAMED("NovaRaven"));
    greetingState("late-while-hidden");
    setPageVisibility("visible");               // Asks again: the current answer.
    await settled();
    greetingState("current");
    a.snap("end");
  };
  // Two questions overlapping, answered newest first: only the newest answer is shown.
  SCENARIOS.spaces_greeting_out_of_order = async function (a) {
    await settled();
    setPageVisibility("hidden");
    setPageVisibility("visible");               // A, held.
    setPageVisibility("hidden");
    setPageVisibility("visible");               // B, held.
    await a.settle("B", ME_NAMED("NovaRaven"));
    greetingState("newest");
    await a.settle("A", ME_NAMED("FoxTrout"));
    greetingState("older-arrived-last");
    a.snap("end");
  };
  // Sign out pressed while a question is pending: the name goes at once and the pending answer shows nothing.
  SCENARIOS.spaces_greeting_sign_out_pending = async function (a) {
    await settled();
    greetingState("first");
    setPageVisibility("hidden");
    setPageVisibility("visible");               // P, held.
    a.respondWith({ status: 503, json: { error: "account_unavailable" } });   // The sign-out itself fails here,
    $("account-menu-btn").click();                                            // so the page stays to be read.
    await wait(20);
    $("account-menu-sign-out").click();
    await wait(20);
    greetingState("signing-out");
    await a.settle("P", ME_NAMED("FoxTrout"));
    greetingState("pending-answered");
    a.snap("end");
  };
  SCENARIOS.spaces_greeting_restored = async function (a) {
    await settled();
    greetingState("first");
    var left = leaveAndReturn();
    greetingState("restored-at-once");
    steps.push({ label: "hidden-on-leaving", value: left });
    await settled();
    greetingState("restored-answered");
    leaveAndReturn();
    await settled();
    greetingState("signed-out-elsewhere");
    leaveAndReturn();
    await settled();
    greetingState("not-asked-again");
    a.snap("end");
  };
  function chooseAppearanceOption(choice) {
    document.querySelector('[data-appearance-choice="' + choice + '"]').click();
    return wait(60);
  }
  SCENARIOS.spaces_placeholders_1280x800 = async function (a) {
    await a.wait(60);
    a.respondWith(manySpaces(6, null), conversationsList([]));
    await a.clickSpaces();
    await until(function () { return document.querySelectorAll("#spaces-list .spaces-item").length === 6; }, "six spaces");
    placeholderState("list-light");
    await chooseAppearanceOption("dark");
    placeholderState("list-dark");
    await a.clickSpacesItem(0);
    await until(function () { return $("spaces-new-name").placeholder.indexOf("Conversation") === 0; }, "conversation field");
    placeholderState("conversations-dark");
    await chooseAppearanceOption("light");
    placeholderState("conversations-light");
    await chooseAppearanceOption("system");               // Nothing is left stored for the scenarios that follow.
    steps.push({ label: "stored", value: localStorage.getItem("kalillac.appearance"), keys: localStorage.length });
    a.snap("end");
  };
  SCENARIOS.spaces_placeholders_360x640 = SCENARIOS.spaces_placeholders_1280x800;
  // The instructions box of a Space that has no instructions yet shows its example as a placeholder.
  SCENARIOS.spaces_placeholder_instructions_1280x800 = async function (a) {
    await a.wait(60);
    openResearchPlan(a);
    await a.clickSpaces();
    await a.clickSpacesItem(0);
    await a.clickSpacesItem(0);
    await until(function () { return !$("space-bar").hidden; }, "space bar");
    a.respondWith(spacesList([{ id: SPACE_A, name: "Research", conversation_count: 1, updated_at: AT }]),
                  conversationsList([]));
    await a.clickSpaces();
    await a.clickSpacesItem(0);
    a.respondWith(spaceRecord("Research", "", 3));
    await clickManage("Instructions");
    await until(function () { return $("spaces-edit-field"); }, "instructions box");
    placeholderState("instructions-light");
    await chooseAppearanceOption("dark");
    placeholderState("instructions-dark");
    await chooseAppearanceOption("system");
    a.snap("end");
  };

  SCENARIOS.spaces_open_send_leave = async function (a) {
    await a.wait(60);
    a.spaces("loaded");
    a.snap("idle");
    openResearchPlan(a);
    await a.clickSpaces();
    a.spaces("listed");
    await a.clickSpacesItem(0);
    a.spaces("space");
    await a.clickSpacesItem(0);
    a.spaces("opened");
    a.snap("opened");
    a.respondWith(savedExchange("Saved reply."));
    await a.send("New question");
    await a.wait(60);
    a.snap("sent");
    await a.leaveSpace();
    a.spaces("left");
    a.snap("left");
  };

  function spaceRecord(name, instructions, version) {
    return { status: 200, json: { space: { id: SPACE_A, name: name, instructions: instructions, version: version,
                                           instructions_updated_at: null, created_at: AT, updated_at: AT } } };
  }
  function manage(label) {
    // Phase 5 navigation: the Space page's tabs, its options menu and the rename/delete dialog (#space-ask).
    var ask = $("space-ask");
    var asking = !!(ask && ask.open);
    var buttons = asking
      ? Array.prototype.map.call(ask.querySelectorAll(".space-ask-actions button"), text)
      : Array.prototype.map.call(document.querySelectorAll("#spaces-manage button"), text);
    var askField = asking && !$("space-ask-field").hidden ? $("space-ask-input") : null;
    var field = askField || document.getElementById("spaces-edit-field");
    // Layout, for the phone-sized run: controls in the open dialog under a 44 px target, the page's
    // horizontal overflow, and whether the name field's placeholder fits inside it.
    var small = Array.prototype.filter.call(
      document.querySelectorAll("dialog[open] button, dialog[open] input, dialog[open] textarea"),
      function (e) { return e.offsetParent !== null && e.getBoundingClientRect().height < 44; }
    ).map(function (e) { return text(e) || e.id; });
    var input = $("spaces-new-name");
    var style = getComputedStyle(input);
    var ctx = document.createElement("canvas").getContext("2d");
    ctx.font = style.font;
    // New conversation (Phase 5): the optional title field and its button, above the conversations. newShown: both
    // are on screen (and no rename/delete question covers them).
    var inputShown = input.offsetParent !== null;
    var newShown = inputShown && $("spaces-new-submit").offsetParent !== null && !asking;
    var room = inputShown ? input.clientWidth - parseFloat(style.paddingLeft) - parseFloat(style.paddingRight) : Infinity;
    var toggle = $("spaces-edit-toggle");
    var shown = function (id) { return !!$(id) && $(id).offsetParent !== null; };
    var dialog = $("spaces-dialog").getBoundingClientRect();
    var tabs = Array.prototype.map.call(document.querySelectorAll("#spaces-tabs .spaces-tab"), function (t) {
      return text(t) + (t.getAttribute("aria-selected") === "true" ? " (selected)" : "");
    });
    steps.push({ label: label, buttons: buttons, field: field ? field.value : null,
                 asking: asking, askTitle: asking ? text($("space-ask-title-text")) : null,
                 askTone: asking ? ask.getAttribute("data-tone") : null,
                 askError: asking ? text($("space-ask-error")) : null,
                 tabs: shown("spaces-tabs") ? tabs : [], menu: shown("spaces-space-menu-btn"),
                 mode: $("spaces-dialog-panel").getAttribute("data-mode"), newShown: newShown,
                 toggle: toggle && toggle.offsetParent !== null ? text(toggle) : null,
                 groups: ["spaces-manage-label", "spaces-list-label", "spaces-new-heading"].filter(shown)
                   .map(function (id) { return text($(id)); }),
                 listShown: shown("spaces-list") || shown("spaces-list-head"),
                 closeInView: $("spaces-close").getBoundingClientRect().bottom <= window.innerHeight + 0.5,
                 dialogInView: dialog.top >= -0.5 && dialog.bottom <= window.innerHeight + 0.5,
                 title: text($("spaces-dialog-title")), status: text($("spaces-status")),
                 tone: $("spaces-status").getAttribute("data-tone"),
                 barName: text($("space-bar-name")), barShown: !$("space-bar").hidden, requestCount: requests.length,
                 viewport: window.innerWidth, overflow: document.documentElement.scrollWidth - window.innerWidth,
                 small: small, placeholderFits: ctx.measureText(input.placeholder).width <= room + 0.5 });
  }
  // Waits (up to 3 s) for what the page draws after a scripted response, instead of a fixed pause.
  async function until(find, label) {
    for (var waited = 0; waited < 3000; waited += 20) {
      var found = find();
      if (found) return found;
      await wait(20);
    }
    throw new Error("HARNESS: never appeared: " + (label || "?") + " | queue " + queue.length +
                    " | requests " + requests.map(function (r) { return (r.method || "GET") + " " + r.url; }).join(", "));
  }
  // The Space page's controls (Phase 5): Rename and Delete are in the Space's options menu, Instructions is a tab,
  // and a rename or deletion is confirmed in #space-ask.
  var MANAGE_PATHS = {
    "Rename": ["spaces-space-menu-btn", "spaces-space-rename"],
    "Delete": ["spaces-space-menu-btn", "spaces-space-delete"],
    "Instructions": ["spaces-tab-instructions"],
    "Delete Space": ["space-ask-confirm"]
  };
  async function clickManage(name) {
    if (MANAGE_PATHS[name]) {
      for (var i = 0; i < MANAGE_PATHS[name].length; i++) {
        var id = MANAGE_PATHS[name][i];
        var control = await until(function () {
          var el = $(id);
          return el && !el.disabled && el.offsetParent !== null ? el : null;
        }, "manage " + name + " " + id);
        control.click();
        await wait(20);
      }
      return wait(80);
    }
    var button = await until(function () {
      return Array.prototype.filter.call(document.querySelectorAll("#spaces-manage button, #spaces-list-head button"),
                                         function (b) { return text(b) === name && !b.disabled && b.offsetParent !== null; })[0];
    }, "manage " + name);
    button.click();
    return wait(80);
  }
  async function submitEdit(value) {
    var ask = $("space-ask");
    if (ask && ask.open && !$("space-ask-field").hidden) {
      $("space-ask-input").value = value;
      $("space-ask-form").requestSubmit();
      return wait(80);
    }
    var field = await until(function () { return document.getElementById("spaces-edit-field"); }, "edit field");
    field.value = value;
    document.querySelector("#spaces-manage form").requestSubmit();
    return wait(80);
  }

  // Inside an open Space conversation: rename the Space (the bar follows), a version conflict on the
  // instructions is reported, not overwritten; saved instructions; then delete, which leaves the Space.
  SCENARIOS.spaces_manage = async function (a) {
    await a.wait(60);
    openResearchPlan(a);
    await a.clickSpaces();
    await a.clickSpacesItem(0);
    await a.clickSpacesItem(0);                     // Open "Plan" in "Research".
    await until(function () { return !$("space-bar").hidden; }, "space bar");
    a.respondWith(spacesList([{ id: SPACE_A, name: "Research", conversation_count: 1, updated_at: AT }]),
                  conversationsList([]));
    await a.clickSpaces();
    await a.clickSpacesItem(0);                     // Back in the dialog, in the open Space.
    manage("space-view");
    a.respondWith(spaceRecord("Research", "Be brief.", 3), spaceRecord("Research 2026", "Be brief.", 4));
    await clickManage("Rename");
    manage("renaming");
    await submitEdit("Research 2026");
    manage("renamed");
    a.respondWith(spaceRecord("Research 2026", "Be brief.", 4),
                  { status: 409, json: { error: "version_conflict", detail: SECRET } });
    await clickManage("Instructions");
    manage("instructions");
    await submitEdit("Cite sources.");
    manage("conflict");
    a.respondWith(spaceRecord("Research 2026", "Changed elsewhere.", 5),
                  spaceRecord("Research 2026", "Cite sources.", 6));
    await clickManage("Cancel");
    await clickManage("Instructions");
    await submitEdit("Cite sources.");
    manage("instructions-saved");
    await clickManage("Delete");
    manage("confirm-delete");
    a.respondWith({ status: 204, body: "" }, spacesList([]));
    await clickManage("Delete Space");
    await until(function () { return text($("spaces-status")) === "Space deleted."; }, "deleted status");
    manage("deleted");
    a.snap("deleted-page");
  };

  // The same management, on a 360 px phone (layout recorded at every step).
  SCENARIOS.spaces_manage_360x640 = SCENARIOS.spaces_manage;

  // Reasoning modes on a Spaces deployment: the picker stays in a Space and the chosen mode goes with the
  // message; a retry keeps the mode it was sent with, even after the picker changed.
  SCENARIOS.spaces_with_modes = async function (a) {
    await a.wait(60);
    openResearchPlan(a);
    await a.clickSpaces();
    await a.clickSpacesItem(0);
    await a.clickSpacesItem(0);
    a.modes("in-space");
    await a.clickMode("deep");
    a.respondWith({ status: 503, json: { error: "service_unavailable" } }, savedExchange("Deep answer."));
    await a.send("Hard question");
    await a.wait(60);
    await a.clickMode("quick");
    await a.clickAction("Retry");
    await a.wait(60);
    a.snap("retried");
  };

  // Editing a Space's conversations (Phase 5: from each conversation's options menu, confirmed in #space-ask): rename one
  // (with the version read first; the open conversation's bar follows), then delete the open one, which leaves it.
  function conversationRows() {
    return Array.prototype.map.call(document.querySelectorAll("#spaces-list .spaces-conv-row .spaces-item-name"), text);
  }
  async function conversationMenu(index, action) {
    var more = await until(function () {
      return document.querySelectorAll("#spaces-list .spaces-conv-row .spaces-more-btn")[index];
    }, "conversation menu " + index);
    more.click();
    await wait(20);
    var item = await until(function () {
      var menu = $(more.getAttribute("aria-controls"));
      return menu && !menu.hidden ? Array.prototype.filter.call(menu.querySelectorAll("button"),
                                                                 function (b) { return text(b) === action; })[0] : null;
    }, "menu item " + action);
    item.click();
    return wait(40);
  }
  SCENARIOS.spaces_conversations_edit = async function (a) {
    await a.wait(60);
    openResearchPlan(a);
    await a.clickSpaces();
    await a.clickSpacesItem(0);
    await a.clickSpacesItem(0);                     // Open "Plan".
    await until(function () { return !$("space-bar").hidden; }, "space bar");
    a.respondWith(spacesList([{ id: SPACE_A, name: "Research", conversation_count: 2, updated_at: AT }]),
                  conversationsList([{ id: CONV_A, title: "Plan", message_count: 2, last_message_at: AT, updated_at: AT },
                                     { id: CONV_B, title: "Notes", message_count: 0, last_message_at: null,
                                       updated_at: AT }]));
    await a.clickSpaces();
    await a.clickSpacesItem(0);
    await until(function () { return conversationRows().length === 2; }, "two conversations");
    steps.push({ label: "editing", mode: $("spaces-dialog-panel").getAttribute("data-mode"),
                 menus: document.querySelectorAll("#spaces-list .spaces-conv-row .spaces-more-btn").length,
                 menuNames: Array.prototype.map.call(
                   document.querySelectorAll("#spaces-list .spaces-conv-row .spaces-more-btn"), text),
                 newShown: $("spaces-new-name").offsetParent !== null && $("spaces-new-submit").offsetParent !== null,
                 rows: conversationRows() });
    a.respondWith({ status: 200, json: { conversation: { id: CONV_A, title: "Plan", version: 2 }, messages: [],
                                         next_before_seq: null } },
                  { status: 200, json: { conversation: { id: CONV_A, title: "Launch plan", version: 3 } } });
    await conversationMenu(0, "Rename");
    var field = await until(function () { return $("space-ask").open && $("space-ask-input"); }, "rename");
    steps.push({ label: "renaming", askTitle: text($("space-ask-title-text")), field: field.value,
                 focused: document.activeElement === field, requestCount: requests.length });
    field.value = "Launch plan";
    $("space-ask-form").requestSubmit();
    await until(function () { return text($("spaces-status")) === "Renamed."; }, "renamed");
    await wait(40);
    steps.push({ label: "renamed", bar: text($("space-bar-title")), rows: conversationRows(), asking: $("space-ask").open,
                 focusedMenu: !!document.activeElement && document.activeElement.classList.contains("spaces-more-btn") });
    a.respondWith({ status: 204, body: "" });
    await conversationMenu(0, "Delete");
    await until(function () { return $("space-ask").open; }, "confirm delete");
    steps.push({ label: "confirm-delete", askTitle: text($("space-ask-title-text")), text: text($("space-ask-text")),
                 tone: $("space-ask").getAttribute("data-tone"),
                 buttons: Array.prototype.map.call($("space-ask").querySelectorAll(".space-ask-actions button"), text),
                 focused: document.activeElement ? text(document.activeElement) : null });
    $("space-ask-confirm").click();
    await until(function () { return text($("spaces-status")) === "Conversation deleted."; }, "deleted");
    steps.push({ label: "deleted", barShown: !$("space-bar").hidden, rows: conversationRows(), asking: $("space-ask").open });
    a.snap("deleted-page");
  };

  // A long saved conversation: earlier messages load above, each turn keeps Copy, the cursor moves on.
  SCENARIOS.spaces_earlier_messages = async function (a) {
    await a.wait(60);
    a.respondWith(
      spacesList([{ id: SPACE_A, name: "Research", conversation_count: 1, updated_at: AT }]),
      conversationsList([{ id: CONV_A, title: "Plan", message_count: 6, last_message_at: AT, updated_at: AT }]),
      { status: 200, json: { conversation: { id: CONV_A, title: "Plan" }, next_before_seq: 5, messages: [
        savedMessage(5, "user", "Third question"), savedMessage(6, "assistant", "Third answer")] } },
      { status: 200, json: { conversation: { id: CONV_A, title: "Plan" }, next_before_seq: null, messages: [
        savedMessage(1, "user", "First question"), savedMessage(2, "assistant", "First answer"),
        savedMessage(3, "user", "Second question"), savedMessage(4, "assistant", "Second answer")] } });
    await a.clickSpaces();
    await a.clickSpacesItem(0);
    await a.clickSpacesItem(0);
    a.snap("opened");
    steps.push({ label: "earlier-shown", count: document.querySelectorAll(".spaces-earlier").length });
    document.querySelector(".spaces-earlier").click();
    await a.wait(120);
    a.snap("expanded");
    steps.push({ label: "earlier-after", count: document.querySelectorAll(".spaces-earlier").length,
                 copies: document.querySelectorAll("#thread .msg-actions").length });
  };

  // A failed send and a stopped one are retried with the same idempotency key; the next message gets
  // a new one; a saved answer has Copy and no Retry.
  SCENARIOS.spaces_retry_keeps_the_key = async function (a) {
    await a.wait(60);
    openResearchPlan(a);
    await a.clickSpaces();
    await a.clickSpacesItem(0);
    await a.clickSpacesItem(0);
    a.respondWith({ status: 503, json: { error: "service_unavailable", detail: SECRET } }, savedExchange("Saved once."),
                  { hang: true }, savedExchange("Second."));
    await a.send("Question");
    await a.wait(60);
    a.snap("failed");
    await a.clickAction("Retry");
    await a.wait(60);
    a.snap("retried");
    await a.send("Another");
    await a.stop();
    await a.wait(60);
    await a.clickAction("Retry");
    await a.wait(60);
    a.snap("after-stop");
  };

  // Create a Space, then a conversation in it: the new conversation opens without loading anything.
  SCENARIOS.spaces_create = async function (a) {
    await a.wait(60);
    a.respondWith(spacesList([]),
                  { status: 201, json: { space: { id: SPACE_B, name: "Trip", instructions: "" } } },
                  conversationsList([]),
                  { status: 201, json: { conversation: { id: CONV_B, title: null } } });
    await a.clickSpaces();
    a.spaces("empty");
    await a.createInSpaces("  Trip  ");
    a.spaces("created-space");
    await a.createInSpaces("");
    a.spaces("created-conversation");
    a.snap("idle");
  };

  // On a 360 px phone, the logo, Account-style buttons and the status icon fit in the header without
  // overlapping or overflowing.
  SCENARIOS.spaces_header_360x640 = async function (a) {
    await a.wait(80);
    var logo = document.getElementById("brand-logo").getBoundingClientRect();
    var end = document.querySelector(".app-header-end").getBoundingClientRect();
    var button = document.querySelector(".app-header .spaces-button").getBoundingClientRect();
    var status = document.getElementById("session-status");
    a.push({ label: "header", viewport: window.innerWidth, logoRight: logo.right, endLeft: end.left,
             endRight: end.right, buttonRight: button.right, scrollWidth: document.documentElement.scrollWidth,
             statusText: status.textContent.replace(/\s+/g, " ").trim(),
             statusIconShown: getComputedStyle(status.querySelector("svg")).display !== "none" });
    a.snap("idle");
  };

  // Spaces on, but this account may not use them: no button, and the chat is unchanged.
  SCENARIOS.spaces_not_offered = async function (a) {
    await a.wait(60);
    a.spaces("loaded");
    a.respondWith(ok("Answer.", "s-1"));
    await a.send("question");
    a.snap("idle");
  };

  // The save status follows only what the server confirmed: saved rows on opening, "Generating…" while a
  // send is in flight, "Saved" for a 200 carrying both stored rows, "not saved" for a named refusal, and
  // "not confirmed" for anything the page cannot know (stopped, lost, a 404, a 200 without stored rows).
  SCENARIOS.spaces_save_status = async function (a) {
    await a.wait(60);
    openResearchPlan(a);
    await a.clickSpaces();
    await a.clickSpacesItem(0);
    await a.clickSpacesItem(0);
    a.spaces("opened");
    a.respondWith({ defer: "first" });
    await a.send("First");
    a.spaces("generating");
    await a.settle("first", savedExchange("Saved one."));
    await a.wait(60);
    a.spaces("saved");
    a.respondWith({ status: 429, json: { error: "account_daily_limit_reached" } });
    await a.send("Second");
    await a.wait(60);
    a.spaces("refused");
    a.respondWith({ hang: true });
    await a.send("Third");
    await a.stop();
    await a.wait(60);
    a.spaces("stopped");
    a.respondWith(savedExchange("Saved three."));
    await a.clickAction("Retry");
    await a.wait(60);
    a.spaces("retried");
    a.respondWith({ reject: "RAW-SECRET network" });
    await a.send("Fourth");
    await a.wait(60);
    a.spaces("lost");
    a.respondWith({ status: 404, json: { error: "not_found" } });
    await a.clickAction("Retry");
    await a.wait(60);
    a.spaces("not-found");
    a.respondWith({ status: 200, json: { assistant_message: { content: "An answer with no stored rows." },
                                         conversation: { id: CONV_A } } });
    await a.clickAction("Retry");
    await a.wait(60);
    a.spaces("no-rows");
    a.respondWith({ status: 503, json: { error: "model_provider_unavailable", detail: SECRET } });
    await a.send("Fifth");
    await a.wait(60);
    a.spaces("provider-failed");
    a.snap("provider-failed-page");
    // A new, empty conversation has nothing to save yet; leaving resets the bar.
    a.respondWith({ status: 201, json: { conversation: { id: CONV_B, title: "New conversation" } } });
    $("space-new").click();
    await a.wait(80);
    a.spaces("new-empty");
    await a.leaveSpace();
    a.spaces("left");
  };

  function manySpaces(count, cursor) {
    var names = ["Research", "Recipes", "Work stuff", "Calculus", "Travel plans", "research notes", "Garden",
                 "Budget 2026", "Reading list", "Python scripts"];
    var items = [];
    for (var i = 0; i < count; i++) {
      var id = (i + 16).toString(16);
      items.push({ id: "aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaa" + id, conversation_count: i,
                   name: i < names.length ? names[i] : "Space " + (i + 1), updated_at: AT });
    }
    return { status: 200, json: { spaces: items, next_cursor: cursor || null } };
  }
  function searchState(label) {
    var input = $("spaces-search-input");
    steps.push({
      label: label, searchShown: !$("spaces-search").hidden, value: input.value,
      placeholder: input.placeholder, type: input.type, labelled: !!document.querySelector('label[for="spaces-search-input"]'),
      hintShown: !$("spaces-dialog-hint").hidden, status: text($("spaces-status")),
      tone: $("spaces-status").getAttribute("data-tone"),
      items: Array.prototype.map.call(document.querySelectorAll("#spaces-list .spaces-item .spaces-item-name"), text),
      title: text($("spaces-dialog-title")), dialogOpen: $("spaces-dialog").open,
      height: Math.round($("spaces-dialog").getBoundingClientRect().height),
      focused: document.activeElement ? (document.activeElement.id || text(document.activeElement)) : null,
      requestCount: requests.length
    });
  }
  async function typeSearch(value) {
    var input = $("spaces-search-input");
    input.focus();
    input.value = value;
    input.dispatchEvent(new Event("input", { bubbles: true }));
    return wait(20);
  }
  function key(target, name) {
    return target.dispatchEvent(new KeyboardEvent("keydown", { key: name, bubbles: true, cancelable: true }));
  }

  // Search Spaces: every Space of the account is loaded (a second page, if the server has one, is followed),
  // and typing filters them on the page: case-insensitive, no request, a helpful empty state, and the
  // keyboard (Escape clears first, Down moves into the list, Enter opens the first match).
  SCENARIOS.spaces_search_1280x800 = async function (a) {
    await a.wait(60);
    var first = manySpaces(6, "cursor-PAGE_2");
    var second = { status: 200, json: { spaces: [
      { id: "bbbbbbbb-bbbb-4bbb-8bbb-bbbbbbbbbbb1", name: "Older research", conversation_count: 3, updated_at: AT },
      { id: "bbbbbbbb-bbbb-4bbb-8bbb-bbbbbbbbbbb2", name: "<b>Markup</b>", conversation_count: 0, updated_at: AT }],
      next_cursor: null } };
    a.respondWith(first, second);
    await a.clickSpaces();
    await until(function () { return document.querySelectorAll("#spaces-list .spaces-item").length === 8; }, "all spaces");
    searchState("listed");
    await typeSearch("RESEARCH");
    searchState("typed");
    await typeSearch("  rk  ");
    searchState("trimmed");
    await typeSearch("zebra");
    searchState("no-match");
    var escaped = key($("spaces-search-input"), "Escape");
    await a.wait(20);
    searchState("escape-clears");
    steps.push({ label: "escape-default", prevented: !escaped });
    await typeSearch("calc");
    key($("spaces-search-input"), "ArrowDown");
    await a.wait(20);
    searchState("arrow-down");
    key(document.activeElement, "ArrowUp");
    await a.wait(20);
    searchState("arrow-up");
    a.respondWith(conversationsList([]));
    key($("spaces-search-input"), "Enter");
    await until(function () { return text($("spaces-dialog-title")) === "Calculus"; }, "opened by Enter");
    searchState("enter-opens");
    // Back: every Space again from the server, with the search still applied and still shown.
    a.respondWith(manySpaces(6));
    await a.spacesBack();
    await until(function () { return document.querySelectorAll("#spaces-list .spaces-item").length > 0; }, "list again");
    searchState("back");
    // A new opening starts with every Space listed.
    $("spaces-close").click();
    await a.wait(40);
    a.respondWith(manySpaces(4));
    await a.clickSpaces();
    await until(function () { return document.querySelectorAll("#spaces-list .spaces-item").length === 4; }, "four spaces");
    searchState("few");
    a.snap("idle");
  };

  // Many Spaces: the dialog stays inside the window, only its list scrolls, and creating, All Spaces and
  // Close stay in view; the arrow keys move through the list.
  function longList(label) {
    var dialog = $("spaces-dialog");
    var body = $("spaces-dialog-body");
    var rect = dialog.getBoundingClientRect();
    var inView = function (el) {
      var r = el.getBoundingClientRect();
      return el.offsetParent !== null && r.top >= rect.top - 0.5 && r.bottom <= rect.bottom + 0.5 &&
             r.bottom <= window.innerHeight + 0.5 && r.top >= -0.5;
    };
    var scrollers = Array.prototype.filter.call(dialog.querySelectorAll("*"), function (el) {
      return el.scrollHeight > el.clientHeight + 1 && /auto|scroll/.test(getComputedStyle(el).overflowY);
    }).map(function (el) { return el.id || el.className; });
    steps.push({
      label: label, viewport: [window.innerWidth, window.innerHeight],
      items: document.querySelectorAll("#spaces-list .spaces-item").length,
      dialogInView: rect.top >= -0.5 && rect.bottom <= window.innerHeight + 0.5,
      dialogScrolls: dialog.scrollHeight > dialog.clientHeight + 1,
      bodyScrolls: body.scrollHeight > body.clientHeight + 1, scrollers: scrollers,
      newInView: inView($("spaces-new-name")) && inView($("spaces-new-submit")),
      closeInView: inView($("spaces-close")), searchInView: inView($("spaces-search-input")),
      titleInView: inView($("spaces-dialog-title")),
      overflow: document.documentElement.scrollWidth - window.innerWidth,
      bodyOverflowX: body.scrollWidth - body.clientWidth,
      small: Array.prototype.filter.call(
        document.querySelectorAll("dialog[open] button, dialog[open] input, dialog[open] textarea"),
        function (e) { return e.offsetParent !== null && e.getBoundingClientRect().height < 44; }
      ).map(function (e) { return text(e) || e.id; }).filter(function (v, i, all) { return all.indexOf(v) === i; }),
      focused: document.activeElement ? (document.activeElement.id || text(document.activeElement.querySelector(".spaces-item-name") || document.activeElement)) : null
    });
  }
  SCENARIOS.spaces_long_list_360x640 = async function (a) {
    await a.wait(60);
    a.respondWith(manySpaces(30));
    await a.clickSpaces();
    await until(function () { return document.querySelectorAll("#spaces-list .spaces-item").length === 30; }, "thirty spaces");
    longList("listed");
    var items = document.querySelectorAll("#spaces-list .spaces-item");
    items[0].focus();
    key(items[0], "ArrowDown");
    await a.wait(20);
    longList("arrow-down");
    key(document.activeElement, "End");
    await a.wait(20);
    longList("end");
    key(document.activeElement, "Home");
    key(document.activeElement, "ArrowUp");
    await a.wait(20);
    longList("up-to-search");
    // One Space with many conversations: the same holds, with its three parts labelled.
    var many = [];
    for (var i = 0; i < 40; i++) {
      many.push({ id: "cccccccc-cccc-4ccc-8ccc-cccccccccc" + (i + 16).toString(16), title: "Conversation " + (i + 1),
                  message_count: 2, last_message_at: AT, updated_at: AT });
    }
    a.respondWith(conversationsList(many));
    await a.clickSpacesItem(0);
    await until(function () { return document.querySelectorAll("#spaces-list .spaces-item").length === 40; }, "forty conversations");
    longList("space");
    manage("space-parts");
    a.snap("idle");
  };
  SCENARIOS.spaces_long_list_1280x800 = SCENARIOS.spaces_long_list_360x640;

  // A Space with more conversations than one page: Show more conversations reads the next page with the
  // server's cursor and adds it; nothing is left out silently, and nothing is listed twice.
  SCENARIOS.spaces_more_conversations = async function (a) {
    await a.wait(60);
    a.respondWith(
      spacesList([{ id: SPACE_A, name: "Research", conversation_count: 3, updated_at: AT }]),
      { status: 200, json: { conversations: [
        { id: CONV_A, title: "Plan", message_count: 2, last_message_at: AT, updated_at: AT },
        { id: CONV_B, title: "Notes", message_count: 4, last_message_at: AT, updated_at: AT }],
        next_cursor: "cursor-NEXT_1" } });
    await a.clickSpaces();
    await a.clickSpacesItem(0);
    await until(function () { return document.querySelector(".spaces-more-row button"); }, "show more");
    var state = function (label) {
      steps.push({ label: label,
        items: Array.prototype.map.call(document.querySelectorAll("#spaces-list .spaces-item"), text),
        more: Array.prototype.map.call(document.querySelectorAll(".spaces-more-row button"), text),
        status: text($("spaces-status")), focused: text(document.activeElement), requestCount: requests.length });
    };
    state("first-page");
    a.respondWith({ status: 200, json: { conversations: [
      { id: CONV_B, title: "Notes", message_count: 4, last_message_at: AT, updated_at: AT },
      { id: "66666666-6666-4666-8666-666666666666", title: "Oldest", message_count: 6, last_message_at: AT,
        updated_at: AT }], next_cursor: null } });
    document.querySelector(".spaces-more-row button").click();
    await until(function () { return document.querySelectorAll("#spaces-list .spaces-item").length === 3; }, "second page");
    state("second-page");
    a.snap("idle");
  };

  // ---- review corrections ---------------------------------------------------------------------------------

  // Ambiguous answers never read as "not saved". A database failure during the save (503 database_unavailable)
  // may have stored the exchange; a retry refused as busy says nothing about the attempt still running. Only
  // the same key returning the stored exchange settles either.
  SCENARIOS.spaces_save_ambiguous = async function (a) {
    await a.wait(60);
    openResearchPlan(a);
    await a.clickSpaces();
    await a.clickSpacesItem(0);
    await a.clickSpacesItem(0);
    a.respondWith({ status: 503, json: { error: "database_unavailable" } });
    await a.send("Committed, acknowledgement lost");
    await a.wait(60);
    a.spaces("commit-acknowledgement-lost");
    a.snap("commit-acknowledgement-lost-page");
    a.respondWith(savedExchange("Recovered committed answer."));
    await a.clickAction("Retry");
    await a.wait(60);
    a.spaces("commit-recovered");
    a.respondWith({ hang: true });
    await a.send("Still running on the server");
    await a.stop();
    await a.wait(60);
    a.spaces("stopped");
    a.respondWith({ status: 409, json: { error: "conversation_busy" } });
    await a.clickAction("Retry");
    await a.wait(60);
    a.spaces("retry-while-original-runs");
    a.respondWith({ status: 429, json: { error: "busy" } });
    await a.clickAction("Retry");
    await a.wait(60);
    a.spaces("retry-refused-still-open");
    a.respondWith(savedExchange("The original did save."));
    await a.clickAction("Retry");
    await a.wait(60);
    a.spaces("reconciled");
    // First attempts (nothing unknown before them): a named refusal does establish that nothing was stored;
    // an answer that speaks of something else, or an unknown code, does not.
    a.respondWith({ status: 409, json: { error: "conversation_busy" } });
    await a.send("Refused while another send holds the conversation");
    await a.wait(60);
    a.spaces("first-attempt-busy");
    a.respondWith({ status: 504, json: { error: "request_timeout" } });
    await a.send("Timed out before the save");
    await a.wait(60);
    a.spaces("first-attempt-timeout");
    a.respondWith({ status: 500, json: { error: "internal_error" } });
    await a.send("An unexpected failure");
    await a.wait(60);
    a.spaces("first-attempt-internal-error");
    a.respondWith({ status: 503, json: { error: "account_unavailable" } });
    await a.send("An account lookup failure");
    await a.wait(60);
    a.spaces("first-attempt-account-unavailable");
    a.respondWith({ status: 409, json: { error: "idempotency_conflict" } });
    await a.send("A key the server already holds");
    await a.wait(60);
    a.spaces("first-attempt-idempotency-conflict");
    a.respondWith({ status: 503, json: { error: "a_code_added_later" } });
    await a.send("A code this page does not know");
    await a.wait(60);
    a.spaces("first-attempt-unknown-code");
    a.respondWith({ status: 502, body: "<html>Bad gateway</html>", contentType: "text/html" });
    await a.send("An answer from something in between");
    await a.wait(60);
    a.spaces("first-attempt-gateway");
    a.snap("end");
  };

  // Start without a title reuses a conversation the list showed as empty. Another tab has since saved an
  // exchange in it: it is read from the server (once) and shown, with its current title, not assumed empty.
  // An empty conversation listed in the Space is opened by choosing it (never by New conversation): it is read from the
  // server like any other, so it shows what the server holds now.
  SCENARIOS.spaces_empty_opens_with_what_the_server_holds = async function (a) {
    await a.wait(60);
    a.respondWith(
      spacesList([{ id: SPACE_A, name: "Research", conversation_count: 1, updated_at: AT }]),
      conversationsList([{ id: CONV_A, title: "New conversation", message_count: 0, last_message_at: null,
                           updated_at: AT }]));
    await a.clickSpaces();
    await a.clickSpacesItem(0);
    await until(function () { return document.querySelector("#spaces-list .spaces-item"); }, "conversations");
    a.type("An unsent draft");
    a.respondWith({ status: 200, json: {
      conversation: { id: CONV_A, title: "Question from the other tab" }, next_before_seq: 7,
      messages: [savedMessage(7, "user", "Question from the other tab"), savedMessage(8, "assistant", "Saved answer")] } });
    await a.clickSpacesItem(0);
    await until(function () { return !$("space-bar").hidden; }, "listed conversation opened");
    a.spaces("reused-existing");
    a.push({ label: "reused-thread", earlier: document.querySelectorAll(".spaces-earlier").length,
             draft: $("composer-input").value, requestCount: requests.length });
    a.snap("reused-page");
    // A conversation this page has just created is still entered without a read.
    a.respondWith(conversationsList([{ id: CONV_A, title: "Question from the other tab", message_count: 2,
                                       last_message_at: AT, updated_at: AT }]),
                  { status: 201, json: { conversation: { id: CONV_B, title: "New conversation" } } });
    $("space-conversations").click();
    await until(function () { return document.querySelector("#spaces-list .spaces-item"); }, "conversations again");
    var before = requests.length;
    await a.createInSpaces("");
    await until(function () { return text($("space-bar-title")) === "New conversation"; }, "new conversation");
    a.spaces("created-new");
    a.push({ label: "created-requests", added: requests.slice(before).map(function (r) {
      return (r.method || "GET") + " " + r.url; }) });
  };

  // A mode no plan has on this deployment: unavailable, and never described as part of Premium.
  async function unoffered(a) {
    await a.wait(60);
    a.modes("start");
    await a.clickMode("deep");
    a.modes("deep-clicked");
    $("mode-learn").click();
    await a.wait(40);
    modesDialogState("opened");
    $("modes-close").click();
    await a.wait(40);
    a.respondWith(ok("Answer.", "s-1"));
    await a.send("question");
    a.snap("sent");
  }
  SCENARIOS.reasoning_unoffered = unoffered;
  SCENARIOS.reasoning_premium_unstated = unoffered;

  // Availability not known. Nothing can be chosen, by click or keys, and no mode is sent (the request runs
  // the server's default); the page says why, never mentioning Premium, and asks again a few times.
  SCENARIOS.reasoning_modes_failed = async function (a) {
    await a.wait(60);
    a.modes("start");
    await a.clickMode("deep");
    a.modes("deep-clicked");
    await a.keyOnMode("quick", "ArrowRight");
    a.modes("arrow-right");
    a.respondWith(ok("Answer.", "s-1"));
    await a.send("question");
    await a.wait(30000);                           // Past every retry.
    a.modes("after-retries");
    a.snap("sent");
  };
  SCENARIOS.reasoning_modes_malformed = SCENARIOS.reasoning_modes_failed;

  // A passing failure: the page recovers on a retry, and only then may a mode be chosen and sent.
  SCENARIOS.reasoning_modes_recovers = async function (a) {
    await a.wait(60);
    a.modes("failed");
    a.respondWith(ok("Answer.", "s-1"), ok("Answer two.", "s-1"));
    await a.send("while unknown");
    await a.wait(2200);                            // The first retry: a 502.
    a.modes("failed-again");
    await a.wait(6200);                            // The second: the answer.
    a.modes("recovered");
    await a.send("after the answer");
    await a.wait(20000);
    a.modes("settled");                            // No more questions once answered.
    a.snap("sent");
  };

  // A late answer: until it arrives nothing is selected or sent; a click says it is still loading.
  SCENARIOS.reasoning_modes_delayed = async function (a) {
    a.modes("pending");
    await a.clickMode("deep");
    a.modes("pending-clicked");
    a.respondWith(ok("Answer.", "s-1"), ok("Answer two.", "s-1"));
    await a.send("before the answer");
    await a.wait(1600);
    a.modes("answered");
    await a.send("after the answer");
    a.snap("sent");
  };

  // The server's default is what is selected once it answers.
  SCENARIOS.reasoning_server_default = async function (a) {
    await a.wait(60);
    a.modes("start");
    a.respondWith(ok("Answer.", "s-1"));
    await a.send("question");
    a.snap("sent");
  };

  // An anonymous visitor on an accounts deployment: the server answers with the Free modes (it has verified
  // no Premium plan), so Deep is locked and is never sent, however it is reached.
  // Phase 4C.3: the account's default mode and response length, from the account answer.
  SCENARIOS.reasoning_preferences_concise = async function (a) {
    await a.wait(120);
    a.modes("start");
    a.respondWith(ok("Answer.", "s-1"), ok("Another answer.", "s-1"));
    await a.send("first question");
    await a.clickMode("balanced");                 // A choice for this conversation only.
    await a.send("second question");
    a.modes("after");
    a.snap("sent");
  };
  SCENARIOS.reasoning_preferences_standard = async function (a) {
    await a.wait(120);
    a.modes("start");
    a.respondWith(ok("Answer.", "s-1"));
    await a.send("question");
    a.snap("sent");
  };
  SCENARIOS.reasoning_preferences_lapsed = async function (a) {
    await a.wait(120);
    a.modes("start");
    a.respondWith(ok("Answer.", "s-1"));
    await a.send("question");
    a.snap("sent");
  };

  /* Phase 4C.3 acceptance correction (PREF-CONVERSATION-01): a genuinely new conversation starts with the account's
     saved default; a mode chosen in a conversation stays with it. "history_too_long" offers New conversation. */
  var TOO_LONG = { status: 422, json: { error: "history_too_long" } };

  // The independent reproduction: Quick saved, Balanced chosen, New conversation, a fresh message.
  SCENARIOS.reasoning_preferences_new_conversation = async function (a) {
    await a.wait(120);
    a.modes("start");
    a.respondWith(ok("First reply.", "s-1"), TOO_LONG, ok("New reply.", "s-2"), ok("Another reply.", "s-2"));
    await a.send("first question");
    await a.clickMode("balanced");
    a.modes("explicit");
    await a.send("one more question");
    await a.clickAction("New conversation");
    a.modes("new-conversation");
    await a.send("fresh question");
    await a.clickMode("balanced");                 // Chosen in the new conversation: it stays with it.
    a.modes("explicit-in-new");
    await a.send("and another");
    a.modes("after");
    a.snap("after");
  };

  // End & erase: the temporary conversation is erased and a new one starts with the default.
  SCENARIOS.reasoning_preferences_erase = async function (a) {
    await a.wait(120);
    a.respondWith(ok("Answer one.", "s-1"), ok("Answer two.", "s-1"), ENDED("removed"), ok("Fresh.", "s-2"));
    await a.send("question one");
    await a.clickMode("balanced");
    await a.send("question two");
    await a.clickErase();
    await a.confirmErase();
    a.modes("erased");
    await a.send("a new question");
    a.snap("after");
  };

  // New conversation asks the account again; its answer arrives after a mode was chosen: the choice stays.
  SCENARIOS.reasoning_preferences_delayed_choice = async function (a) {
    await a.wait(120);
    a.respondWith(ok("First reply.", "s-1"), TOO_LONG, ok("New reply.", "s-2"));
    await a.send("first question");
    await a.clickMode("balanced");
    await a.send("one more question");
    await a.clickAction("New conversation");
    a.modes("new-conversation");
    await a.clickMode("balanced");
    a.modes("chosen");
    await a.settle("me", ME_NAMED_PREFERRING("quick", "standard"));
    a.modes("settled");
    await a.send("fresh question");
    a.snap("after");
  };

  // The account's default changed elsewhere; the answer arrives while the new conversation still has no choice: the
  // new conversation starts with the latest default.
  SCENARIOS.reasoning_preferences_changed_default = async function (a) {
    await a.wait(120);
    a.respondWith(ok("First reply.", "s-1"), TOO_LONG, ok("New reply.", "s-2"));
    await a.send("first question");
    await a.clickMode("balanced");
    await a.send("one more question");
    await a.clickAction("New conversation");
    a.modes("new-conversation");
    await a.settle("me", ME_NAMED_PREFERRING("balanced", "standard"));
    a.modes("settled");
    await a.send("fresh question");
    a.snap("after");
  };

  // A message is in flight when the answer naming another default arrives: the message keeps its mode, and so does the
  // conversation it began.
  SCENARIOS.reasoning_preferences_begun = async function (a) {
    await a.wait(120);
    a.respondWith(ok("First reply.", "s-1"), TOO_LONG, { defer: "reply" }, ok("Next reply.", "s-2"));
    await a.send("first question");
    await a.clickMode("balanced");
    await a.send("one more question");
    await a.clickAction("New conversation");
    a.modes("new-conversation");
    await a.send("fresh question");
    await a.settle("me", ME_NAMED_PREFERRING("balanced", "standard"));
    a.modes("in-flight");
    await a.settle("reply", ok("Fresh reply.", "s-2"));
    a.modes("answered");
    await a.send("next question");
    a.snap("after");
  };

  // A saved mode the plan no longer includes: a new conversation falls back to the deployment's default, and says why.
  SCENARIOS.reasoning_preferences_lapsed_new = async function (a) {
    await a.wait(120);
    a.modes("start");
    a.respondWith(TOO_LONG, ok("New reply.", "s-2"));
    await a.clickMode("quick");
    a.modes("explicit");
    await a.send("first question");
    await a.clickAction("New conversation");
    a.modes("new-conversation");
    await a.send("fresh question");
    a.snap("after");
  };

  // Premium, with Deep saved: a new conversation starts with Deep again.
  SCENARIOS.reasoning_preferences_premium_new = async function (a) {
    await a.wait(120);
    a.modes("start");
    a.respondWith(TOO_LONG, ok("New reply.", "s-2"));
    await a.clickMode("quick");
    await a.send("first question");
    await a.clickAction("New conversation");
    a.modes("new-conversation");
    await a.send("fresh question");
    a.snap("after");
  };

  // No saved default (Kalillac's default): the selection stays as it is, as before Phase 4C.3.
  SCENARIOS.reasoning_preferences_none_new = async function (a) {
    await a.wait(120);
    a.modes("start");
    a.respondWith(TOO_LONG, ok("New reply.", "s-2"));
    await a.clickMode("quick");
    await a.send("first question");
    await a.clickAction("New conversation");
    a.modes("new-conversation");
    await a.send("fresh question");
    a.snap("after");
  };

  // A visitor (signed out): no account default; the selection stays as it is, and no preference is sent.
  SCENARIOS.reasoning_preferences_anonymous = SCENARIOS.reasoning_preferences_none_new;

  // New conversation asks the account; another account answers: the page is replaced, and that account's default is
  // never applied here.
  SCENARIOS.reasoning_preferences_switched = async function (a) {
    await a.wait(120);
    a.modes("start");
    a.respondWith(TOO_LONG);
    await a.clickMode("quick");
    await a.send("first question");
    await a.clickAction("New conversation");
    await a.wait(120);
    a.modes("after-switch");
    a.snap("after");
  };

  // Spaces: an existing conversation opened keeps the selection; the Space bar's New conversation starts with the
  // default; a mode chosen there stays until the Space is left, and leaving starts a new temporary conversation.
  SCENARIOS.reasoning_preferences_space = async function (a) {
    await a.wait(120);
    a.modes("start");
    await a.clickMode("balanced");
    openResearchPlan(a);
    await a.clickSpaces();
    await a.clickSpacesItem(0);
    await a.clickSpacesItem(0);
    await until(function () { return !$("space-bar").hidden; }, "space bar");
    a.modes("reopened");
    a.respondWith({ status: 201, json: { conversation: { id: CONV_B, title: null } } });
    $("space-new").click();
    await a.wait(120);
    a.modes("new-space-conversation");
    a.respondWith({ status: 200, json: { user_message: savedMessage(1, "user", "fresh question"),
                                         assistant_message: savedMessage(2, "assistant", "fresh answer"),
                                         conversation: { id: CONV_B } } });
    await a.send("fresh question");
    await a.wait(60);
    await a.clickMode("balanced");
    a.modes("explicit-in-space");
    await a.leaveSpace();
    a.modes("left");
    a.respondWith(ok("Temporary reply.", "s-9"));
    await a.send("temporary question");
    a.snap("after");
  };

  // The Spaces list's New conversation: always created (2026-12-05), whether or not the Space already holds an empty one.
  SCENARIOS.reasoning_preferences_space_start_beside_empty = async function (a) {
    await a.wait(120);
    await a.clickMode("balanced");
    a.modes("explicit");
    a.respondWith(
      spacesList([{ id: SPACE_A, name: "Research", conversation_count: 2, updated_at: AT }]),
      conversationsList([{ id: CONV_A, title: "Plan", message_count: 2, last_message_at: AT, updated_at: AT },
                         { id: CONV_B, title: null, message_count: 0, last_message_at: null, updated_at: AT }]),
      { status: 201, json: { conversation: { id: CONV_NEW, title: null } } });
    await a.clickSpaces();
    await a.clickSpacesItem(0);
    await a.createInSpaces("");
    await until(function () { return !$("space-bar").hidden; }, "space bar");
    a.modes("started");
    a.snap("after");
  };
  SCENARIOS.reasoning_preferences_space_start_create = async function (a) {
    await a.wait(120);
    await a.clickMode("balanced");
    a.modes("explicit");
    a.respondWith(
      spacesList([{ id: SPACE_A, name: "Research", conversation_count: 1, updated_at: AT }]),
      conversationsList([{ id: CONV_A, title: "Plan", message_count: 2, last_message_at: AT, updated_at: AT }]),
      { status: 201, json: { conversation: { id: CONV_B, title: null } } });
    await a.clickSpaces();
    await a.clickSpacesItem(0);
    await a.createInSpaces("");
    await until(function () { return !$("space-bar").hidden; }, "space bar");
    a.modes("started");
    a.snap("after");
  };

  SCENARIOS.reasoning_anonymous = async function (a) {
    await a.wait(60);
    a.modes("start");
    await a.clickMode("deep");
    a.modes("deep-clicked");
    await a.keyOnMode("balanced", "ArrowRight");
    await a.keyOnMode("quick", "ArrowLeft");
    a.modes("keys");
    a.respondWith(ok("Answer.", "s-1"));
    await a.send("question");
    a.snap("sent");
  };

  // The keyboard's own route to the explanation: the arrow keys move among the usable modes and skip the
  // unavailable one, yet Learn more is in the page and the tab order (out of sight until focused) from the
  // moment the server's answer arrives, with no click on the unavailable mode. The real key presses are in
  // test_frontend_error_contract.py (this page only waits, for a browser driven by its keyboard).
  SCENARIOS.reasoning_keyboard = async function (a) {
    await a.wait(60);
    a.modes("start");
    var reached = [];
    document.querySelector('.mode-option[aria-checked="true"]').focus();
    for (var i = 0; i < 4; i++) {
      document.activeElement.dispatchEvent(new KeyboardEvent("keydown", { key: "ArrowRight", bubbles: true, cancelable: true }));
      reached.push(document.activeElement.getAttribute("data-mode"));
    }
    a.modes("after-arrows");
    a.push({ label: "arrow-path", reached: reached });
    $("mode-learn").focus();                       // What Tab does next; the real key is pressed in the test.
    a.modes("learn-focused");
    a.respondWith(ok("Answer.", "s-1"));
    await a.send("question");
    a.snap("sent");
  };
  SCENARIOS.reasoning_keyboard_live = async function (a) {
    a.snap("idle");
    await a.wait(600000);                          // Left open for the test's real key presses.
  };


  // ---- Phase 5 navigation: My Spaces beside the conversation (wide screens) and in the drawer (phones) ----------
  // Its background reads are answered from NAV_ANSWERS (navRequests); everything the customer does goes through the
  // queue as before, so each step's requests are exactly the ones it should make.
  var LONG_SPACE = "A Space whose name is long enough to need a second line in the side panel";
  var navListsSet = false;
  function navLists() {
    navListsSet = true;
    NAV_ANSWERS.spaces = spacesList([{ id: SPACE_A, name: "Research", conversation_count: 2, updated_at: AT },
                                     { id: SPACE_B, name: LONG_SPACE, conversation_count: 0, updated_at: AT }]);
    NAV_ANSWERS.conversations[SPACE_A] = conversationsList([
      { id: CONV_A, title: "Plan", message_count: 2, last_message_at: AT, updated_at: AT },
      { id: CONV_B, title: "Budget", message_count: 2, last_message_at: AT, updated_at: AT }]);
  }
  function navTree(where) { return $(where === "drawer" ? "spaces-drawer-tree" : "spaces-side-tree"); }
  function navConv(where, index) { return navTree(where).querySelectorAll(".nav-conv")[index]; }
  function focusName() {
    var el = document.activeElement;
    if (!el || el === document.body) return null;
    return el.id || el.getAttribute("data-nav-key") || text(el);
  }
  function navState(a, label, where) {
    where = where || "side";
    var tree = navTree(where), side = $("spaces-side"), drawer = $("spaces-drawer"), menuBtn = $("nav-menu-btn");
    var spacesBtn = document.querySelector(".app-header .spaces-button");
    var mode = document.querySelector('.mode-option[aria-checked="true"]');
    a.push({
      label: label,
      sideShown: !!side && !side.hidden && getComputedStyle(side).display !== "none",
      panelShown: !!$("spaces-side-panel") && !$("spaces-side-panel").hidden,
      toggle: [$("spaces-side-toggle").getAttribute("aria-expanded"), text($("spaces-side-toggle-text"))],
      drawerOpen: !!drawer && drawer.open,
      menuButtonShown: !!menuBtn && getComputedStyle(menuBtn).display !== "none",
      spacesButtonShown: !!spacesBtn && getComputedStyle(spacesBtn).display !== "none",
      spaces: Array.prototype.map.call(tree.querySelectorAll(".nav-space-toggle"), function (b) {
        return [text(b.querySelector(".nav-name")), b.getAttribute("aria-expanded"), b.classList.contains("is-current")];
      }),
      spaceNames: Array.prototype.map.call(tree.querySelectorAll(".nav-space-toggle"), function (b) {
        var name = b.querySelector(".nav-name");
        return { text: text(b), lines: Math.round(name.getBoundingClientRect().height / parseFloat(getComputedStyle(name).lineHeight)),
                 fits: name.scrollWidth <= name.clientWidth + 1, height: b.getBoundingClientRect().height };
      }),
      conversations: Array.prototype.map.call(tree.querySelectorAll(".nav-conv"), function (b) {
        return [text(b.querySelector(".nav-name")), b.getAttribute("aria-current"), b.getAttribute("aria-disabled")];
      }),
      manage: Array.prototype.map.call(tree.querySelectorAll(".nav-manage"), text),
      busy: tree.getAttribute("aria-busy"),
      status: text($(where === "drawer" ? "spaces-drawer-status" : "spaces-side-status")),
      planCard: $("spaces-drawer-plan").hidden ? null : text($("spaces-drawer-plan")),
      navRequests: navRequests.map(function (r) { return r.url; }),
      requests: requests.map(function (r) { return (r.method || "GET") + " " + r.url; }),
      leaveOpen: !!$("leave-dialog").open, spacesOpen: !!$("spaces-dialog").open,
      barShown: !$("space-bar").hidden, barName: text($("space-bar-name")), barTitle: text($("space-bar-title")),
      users: Array.prototype.map.call(document.querySelectorAll("#thread .msg-user .bubble"), text),
      draft: $("composer-input").value,
      mode: mode ? mode.getAttribute("data-mode") : null,
      scrollTop: Math.round($("conversation").scrollTop),
      focused: focusName(),
      overflow: document.documentElement.scrollWidth - window.innerWidth
    });
  }

  // The side panel: listed on load, a Space opened in place; a conversation chosen over a temporary one asks first
  // (Cancel keeps everything); hiding the panel while it opens abandons it (the late answer enters nothing); chosen
  // again it opens, focus in the message box; hiding and showing the panel then changes nothing but the panel.
  SCENARIOS.spaces_nav_side_1280x800 = async function (a) {
    navLists();
    await a.wait(60);
    await until(function () { return navTree("side").querySelectorAll(".nav-space-toggle").length === 2; }, "side listed");
    navState(a, "loaded");
    a.respondWith(ok("A temporary answer.", "s-1"));
    await a.send("A temporary question");
    await a.wait(80);
    a.type("An unsent draft");
    navTree("side").querySelector(".nav-space-toggle").click();
    await until(function () { return navConv("side", 1); }, "conversations");
    navState(a, "expanded");
    navConv("side", 0).click();
    await a.wait(40);
    navState(a, "asked");
    $("leave-dialog-cancel").click();
    await a.wait(40);
    navState(a, "cancelled");
    a.respondWith({ defer: "open-plan" });
    navConv("side", 0).click();
    await a.wait(20);
    $("leave-dialog-confirm").click();
    await a.wait(20);
    navState(a, "pending");
    $("spaces-side-toggle").focus();
    $("spaces-side-toggle").click();
    await a.wait(40);
    navState(a, "hidden");
    await a.settle("open-plan", conversationAnswer(CONV_A, "Plan", "Plan"));
    await a.wait(80);
    navState(a, "late-answer");
    $("spaces-side-toggle").click();
    await until(function () { return navConv("side", 0); }, "shown again");
    navState(a, "shown-again");
    a.respondWith(conversationAnswer(CONV_A, "Plan", "Plan"));
    navConv("side", 0).click();
    await a.wait(20);
    $("leave-dialog-confirm").click();
    await until(function () { return !$("space-bar").hidden; }, "entered");
    await a.wait(150);                               // The dialogs' late close events.
    navState(a, "entered");
    a.type("A draft in Plan");
    $("spaces-side-toggle").focus();                 // As a click on it would.
    $("spaces-side-toggle").click();
    await a.wait(60);
    navState(a, "hidden-in-space");
    $("spaces-side-toggle").click();
    await a.wait(60);
    navState(a, "shown-in-space");
  a.snap("end");
  };

  // A conversation still opening from the side panel never replaces the one on screen once a message is sent, or once
  // the Space is exited; nor once the Spaces dialog is opened.
  SCENARIOS.spaces_nav_late_1280x800 = async function (a) {
    navLists();
    await a.wait(60);
    await until(function () { return navTree("side").querySelectorAll(".nav-space-toggle").length === 2; }, "side listed");
    navTree("side").querySelector(".nav-space-toggle").click();
    await until(function () { return navConv("side", 1); }, "conversations");
    a.respondWith(conversationAnswer(CONV_A, "Plan", "Plan"));
    navConv("side", 0).click();
    await until(function () { return !$("space-bar").hidden; }, "entered");
    await a.wait(60);
    navState(a, "in-plan");
    a.respondWith({ defer: "open-budget" });
    navConv("side", 1).click();
    await a.wait(20);
    navState(a, "budget-pending");
    a.respondWith(savedExchange("Saved reply."));
    await a.send("A question in Plan");
    await a.wait(120);
    await a.settle("open-budget", conversationAnswer(CONV_B, "Budget", "Budget"));
    await a.wait(80);
    navState(a, "after-send");
    a.respondWith({ defer: "open-budget-2" });
    navConv("side", 1).click();
    await a.wait(20);
    $("space-leave").click();
    await a.wait(40);
    await a.settle("open-budget-2", conversationAnswer(CONV_B, "Budget", "Budget"));
    await a.wait(80);
    navState(a, "after-exit");
    a.respondWith({ defer: "open-budget-3" });
    navConv("side", 1).click();
    await a.wait(20);
    a.respondWith(spacesList([{ id: SPACE_A, name: "Research", conversation_count: 2, updated_at: AT }]));
    await a.clickSpaces();
    await a.settle("open-budget-3", conversationAnswer(CONV_B, "Budget", "Budget"));
    await a.wait(80);
    navState(a, "after-dialog");
    $("spaces-close").click();
    await a.wait(60);
    a.snap("end");
  };

  // The drawer (a phone): opened by the menu button, read when it opens; Escape while a conversation is opening abandons
  // it and returns focus to the menu button; chosen again it opens the conversation and closes, focus in the message
  // box; reopened, it marks the conversation on screen; Close returns focus to the menu button and changes nothing.
  SCENARIOS.spaces_nav_drawer_390x844 = async function (a) {
    navLists();
    await a.wait(80);
    navState(a, "loaded", "drawer");
    $("nav-menu-btn").focus();
    $("nav-menu-btn").click();
    await until(function () { return navTree("drawer").querySelectorAll(".nav-space-toggle").length === 2; }, "drawer listed");
    navState(a, "opened", "drawer");
    navTree("drawer").querySelector(".nav-space-toggle").click();
    await until(function () { return navConv("drawer", 1); }, "drawer conversations");
    navState(a, "expanded", "drawer");
    a.respondWith({ defer: "open-plan" });
    navConv("drawer", 0).click();
    await a.wait(20);
    navState(a, "pending", "drawer");
    await escapeDialog("spaces-drawer");
    navState(a, "escaped", "drawer");
    await a.settle("open-plan", conversationAnswer(CONV_A, "Plan", "Plan"));
    await a.wait(80);
    navState(a, "late-answer", "drawer");
    $("nav-menu-btn").click();
    await until(function () { return navConv("drawer", 0); }, "drawer again");
    a.respondWith(conversationAnswer(CONV_A, "Plan", "Plan"));
    navConv("drawer", 0).click();
    await until(function () { return !$("space-bar").hidden; }, "entered");
    await a.wait(150);
    navState(a, "entered", "drawer");
    a.type("A draft in Plan");
    $("nav-menu-btn").click();
    await until(function () { return navConv("drawer", 0); }, "drawer with the open conversation");
    await a.wait(40);
    navState(a, "reopened", "drawer");
    $("spaces-drawer-close").click();
    await a.wait(80);
    navState(a, "closed", "drawer");
  a.snap("end");
  };

  // Focus (Codex's correction): the Spaces dialog dismissed returns focus to the control that opened it; a conversation
  // chosen in it leaves focus in the message box, and the dialog's late close event does not take it back.
  SCENARIOS.spaces_nav_focus_1280x800 = async function (a) {
    navLists();
    await a.wait(60);
    await until(function () { return navTree("side").querySelectorAll(".nav-space-toggle").length === 2; }, "side listed");
    navTree("side").querySelector(".nav-space-toggle").click();
    await until(function () { return navConv("side", 1); }, "conversations");
    a.respondWith(conversationAnswer(CONV_A, "Plan", "Plan"));
    navConv("side", 0).click();
    await until(function () { return !$("space-bar").hidden; }, "entered");
    await a.wait(60);
    a.respondWith(conversationsList([{ id: CONV_A, title: "Plan", message_count: 2, last_message_at: AT, updated_at: AT },
                                     { id: CONV_B, title: "Budget", message_count: 2, last_message_at: AT, updated_at: AT }]));
    $("space-conversations").focus();
    $("space-conversations").click();
    await until(function () { return $("spaces-dialog").open && document.querySelector("#spaces-list .spaces-item"); }, "dialog");
    await escapeDialog("spaces-dialog");
    await a.wait(60);
    navState(a, "dismissed-from-conversations");
    a.respondWith(conversationsList([{ id: CONV_A, title: "Plan", message_count: 2, last_message_at: AT, updated_at: AT },
                                     { id: CONV_B, title: "Budget", message_count: 2, last_message_at: AT, updated_at: AT }]),
                  conversationAnswer(CONV_B, "Budget", "Budget"));
    $("space-conversations").click();
    await a.clickSpacesItem(1);
    await until(function () { return text($("space-bar-title")) === "Budget"; }, "Budget");
    await a.wait(200);
    navState(a, "chosen-in-dialog");
    a.respondWith(spacesList([{ id: SPACE_A, name: "Research", conversation_count: 2, updated_at: AT }]));
    document.querySelector(".app-header .spaces-button").focus();
    await a.clickSpaces();
    $("spaces-close").click();
    await a.wait(80);
    navState(a, "closed-from-header");
    $("space-bar-space").focus();
    a.respondWith(conversationsList([]));
    $("space-bar-space").click();
    await until(function () { return $("spaces-dialog").open && text($("spaces-dialog-title")) === "Research"; }, "crumb");
    await a.wait(40);
    navState(a, "crumb-opened");
    await escapeDialog("spaces-dialog");
    await a.wait(60);
    navState(a, "crumb-dismissed");
  a.snap("end");
  };


  // ---- Spaces conversation integrity (2026-12-05) ------------------------------------------------------------------
  // The Space bar's New conversation and the Conversations dialog's New conversation are one creation for the page:
  // nothing is sent while it is pending, no second creation request is made, an empty conversation is never reused,
  // its result is entered only where it was asked, a list older than it never hides it, and a failure stays said.
  var CONV_NEW = "66666666-6666-4666-8666-666666666666";
  var CONV_NEW2 = "77777777-7777-4777-8777-777777777777";
  var CONV_C = "88888888-8888-4888-8888-888888888888";
  var PLAN_ROW = { id: CONV_A, title: "Plan", message_count: 2, last_message_at: AT, updated_at: AT };
  function createdConversation(id, title) {
    return { status: 201, json: { conversation: { id: id, title: title === undefined ? null : title, version: 1,
                                                  message_count: 0 } } };
  }
  function storedExchange(conversationId, reply) {
    return { status: 200, json: { user_message: savedMessage(1, "user", "x"),
                                  assistant_message: savedMessage(2, "assistant", reply || "Saved reply."),
                                  conversation: { id: conversationId } } };
  }
  async function toPlan(a) {
    openResearchPlan(a);
    await a.clickSpaces();
    await a.clickSpacesItem(0);
    await a.clickSpacesItem(0);
    await until(function () { return !$("space-bar").hidden && text($("space-bar-title")) === "Plan"; }, "Plan");
    await a.wait(40);
  }
  // Everything the creation can change, as the page shows it, and every request so far.
  function creationState(a, label) {
    var side = $("spaces-side-tree");
    a.push({
      label: label,
      barShown: !$("space-bar").hidden, barName: text($("space-bar-name")), barTitle: text($("space-bar-title")),
      save: [$("space-save").getAttribute("data-state"), text($("space-save-text"))],
      newDisabled: $("space-new").disabled,
      sendDisabled: $("send-btn").disabled,
      spacesOpen: !!$("spaces-dialog").open,
      dialogTitle: text($("spaces-dialog-title")),
      status: text($("spaces-status")), tone: $("spaces-status").getAttribute("data-tone"),
      titleField: $("spaces-new-name").value,
      startMarked: $("spaces-new-submit").getAttribute("aria-disabled"),
      dialogItems: Array.prototype.map.call(document.querySelectorAll("#spaces-list .spaces-item"), function (b) {
        return [text(b).replace(/\s+/g, " ").trim(), b.getAttribute("aria-current")];
      }),
      side: side ? Array.prototype.map.call(side.querySelectorAll(".nav-conv"), function (b) {
        return [b.getAttribute("data-nav-key"), text(b.querySelector(".nav-name")), b.getAttribute("aria-current")];
      }) : [],
      sideCounts: side ? Array.prototype.map.call(side.querySelectorAll(".nav-space-toggle"), function (b) {
        var badge = b.querySelector(".nav-count");
        return [text(b.querySelector(".nav-name")), badge ? text(badge) : null];
      }) : [],
      users: Array.prototype.map.call(document.querySelectorAll("#thread .msg-user .bubble"), text),
      draft: $("composer-input").value,
      requests: requests.map(function (r) { return (r.method || "GET") + " " + r.url; }),
      bodies: requests.map(function (r) { return r.body; }),
      aborted: requests.filter(function (r) { return r.aborted; }).map(function (r) { return r.method + " " + r.url; }),
      armedTimers: creationTimers.filter(function (t) { return !t.cleared && !t.fired; }).length,
      // The dialog's Try again for a Space's list that could not be read (targeted corrections, 2026-12-06).
      retry: Array.prototype.map.call(document.querySelectorAll("#spaces-list .spaces-more-row button"), function (b) {
        return [text(b), b.getAttribute("aria-describedby"), b.type, b.disabled];
      }),
      navRequests: navRequests.map(function (r) { return r.url; })
    });
  }
  function untilEntered(id, label) {
    return until(function () {
      var key = 'c:' + SPACE_A + ':' + id;
      return !$("space-bar").hidden && !$("spaces-dialog").open &&
        !document.querySelector("#thread .msg-user") && $("space-save").getAttribute("data-state") === "auto" &&
        (!$("spaces-side-tree") || !navTree("side").querySelector(".nav-conv") ||
         !!navTree("side").querySelector('[data-nav-key="' + key + '"][aria-current="true"]'));
    }, label || "entered " + id);
  }

  // F1: a message sent (Enter, Send, the form) while the Space bar's New conversation is pending is not sent to the
  // conversation being replaced; the draft stays and goes to the new conversation once it is confirmed.
  SCENARIOS.spaces_create_send_while_pending = async function (a) {
    await a.wait(60);
    await toPlan(a);
    a.type("Draft for the new conversation");
    creationState(a, "before");
    a.respondWith({ defer: "create" });
    $("space-new").click();
    await a.wait(20);
    creationState(a, "pending");
    // A message save the harness would answer, were any sent now.
    a.respondWith(storedExchange(CONV_A, "Wrong conversation."));
    await a.pressEnter();
    a.clickSend();
    await a.submitForm();
    $("space-new").click();                           // Again: refused while pending.
    await a.wait(30);
    creationState(a, "attempted");
    queue.length = 0;                                 // Nothing was sent: the save answer above is unused.
    await a.settle("create", createdConversation(CONV_NEW, null));
    await untilEntered(CONV_NEW);
    creationState(a, "entered");
    a.respondWith(storedExchange(CONV_NEW));
    a.clickSend();
    await until(function () { return document.querySelector("#thread .msg-user"); }, "sent");
    await a.wait(80);
    creationState(a, "sent");
    a.snap("end");
  };

  // F1 + F2: from a named empty conversation, then an unnamed empty one, New conversation creates a distinct one each
  // time; an example prompt chosen while one is pending fills the box but is not sent until it is confirmed.
  SCENARIOS.spaces_create_from_empty_with_prompt = async function (a) {
    await a.wait(60);
    a.respondWith(spacesList([{ id: SPACE_A, name: "Research", conversation_count: 0, updated_at: AT }]),
                  conversationsList([]), createdConversation(CONV_C, "Kickoff"));
    await a.clickSpaces();
    await a.clickSpacesItem(0);
    await until(function () { return text($("spaces-dialog-title")) === "Research" && text($("spaces-status")); }, "Research");
    await a.createInSpaces("Kickoff");
    await until(function () { return !$("space-bar").hidden && text($("space-bar-title")) === "Kickoff"; }, "Kickoff");
    await a.wait(40);
    creationState(a, "named-empty");
    a.respondWith({ defer: "create" });
    $("space-new").click();
    await a.wait(20);
    creationState(a, "pending");
    a.respondWith(storedExchange(CONV_C, "Wrong conversation."));
    document.querySelector(".hint").click();
    await a.pressEnter();
    a.clickSend();
    await a.wait(30);
    creationState(a, "prompt-held");
    queue.length = 0;
    await a.settle("create", createdConversation(CONV_NEW, null));
    await untilEntered(CONV_NEW);
    creationState(a, "unnamed-empty");
    a.respondWith(createdConversation(CONV_NEW2, null));
    $("space-new").click();
    await until(function () { return requests.length && requests[requests.length - 1].method === "POST" &&
                                     !$("space-new").disabled; }, "second created");
    await a.wait(60);
    creationState(a, "second");
    a.respondWith(storedExchange(CONV_NEW2));
    a.clickSend();
    await until(function () { return document.querySelector("#thread .msg-user"); }, "sent");
    await a.wait(80);
    creationState(a, "sent");
    a.snap("end");
  };

  // F2: the dialog's New conversation creates a distinct conversation beside empty ones (the server's default title,
  // untitled, and named), untitled and then named; none of them is read, changed or removed.
  SCENARIOS.spaces_create_never_reuses = async function (a) {
    await a.wait(60);
    var listed = [
      { id: CONV_A, title: "New conversation", message_count: 0, last_message_at: null, updated_at: AT },
      { id: CONV_B, title: null, message_count: 0, last_message_at: null, updated_at: AT },
      { id: CONV_C, title: "Kickoff", message_count: 0, last_message_at: null, updated_at: AT }];
    a.respondWith(spacesList([{ id: SPACE_A, name: "Research", conversation_count: 3, updated_at: AT }]),
                  conversationsList(listed), { defer: "create" });
    await a.clickSpaces();
    await a.clickSpacesItem(0);
    await until(function () { return document.querySelectorAll("#spaces-list .spaces-item").length === 3; }, "listed");
    await a.createInSpaces("");
    creationState(a, "pending");
    await a.settle("create", createdConversation(CONV_NEW, null));
    await untilEntered(CONV_NEW);
    creationState(a, "entered");
    a.respondWith(conversationsList([{ id: CONV_NEW, title: null, message_count: 0, last_message_at: null, updated_at: AT }]
                                      .concat(listed)),
                  createdConversation(CONV_NEW2, "Launch plan"));
    $("space-conversations").click();
    await until(function () { return document.querySelectorAll("#spaces-list .spaces-item").length === 4; }, "relisted");
    await a.wait(40);
    creationState(a, "listed-after");
    await a.createInSpaces("Launch plan");
    await until(function () { return text($("space-bar-title")) === "Launch plan" && !$("spaces-dialog").open; }, "named");
    await a.wait(40);
    creationState(a, "named");
    a.snap("end");
  };

  // F3, the Space bar first: while its creation is pending, the dialog's New conversation (opened from Conversations)
  // and further presses of the Space bar's are refused; one request, and the title typed in the dialog stays.
  SCENARIOS.spaces_create_overlap_bar_first = async function (a) {
    await a.wait(60);
    await toPlan(a);
    a.type("Draft kept through both");
    a.respondWith({ defer: "bar" });
    $("space-new").click();
    $("space-new").click();
    $("space-new").click();
    await a.wait(20);
    a.respondWith(conversationsList([PLAN_ROW]), { defer: "dialog" });
    $("space-conversations").click();
    await until(function () { return $("spaces-dialog").open && document.querySelector("#spaces-list .spaces-item"); }, "dialog");
    await a.wait(40);
    await a.createInSpaces("Second title");
    await a.createInSpaces("Second title");
    creationState(a, "pending");
    await a.settle("bar", createdConversation(CONV_NEW, null));
    await untilEntered(CONV_NEW);
    creationState(a, "entered");
    if (deferred.dialog) await a.settle("dialog", createdConversation(CONV_NEW2, "Second title"));
    await a.wait(80);
    creationState(a, "settled");
    a.snap("end");
  };

  // F3, the dialog first: while its creation is pending, the Space bar's New conversation and a second dialog
  // submission are refused; one request, and the dialog's title is the new conversation's.
  SCENARIOS.spaces_create_overlap_dialog_first = async function (a) {
    await a.wait(60);
    await toPlan(a);
    a.type("Draft kept through both");
    a.respondWith(conversationsList([PLAN_ROW]), { defer: "dialog" }, { defer: "bar" });
    $("space-conversations").click();
    await until(function () { return $("spaces-dialog").open && document.querySelector("#spaces-list .spaces-item"); }, "dialog");
    await a.wait(40);
    await a.createInSpaces("Dialog title");
    $("space-new").click();
    await a.wait(20);
    await a.createInSpaces("Dialog title");
    creationState(a, "pending");
    await a.settle("dialog", createdConversation(CONV_NEW, "Dialog title"));
    await until(function () { return text($("space-bar-title")) === "Dialog title" && !$("spaces-dialog").open; }, "entered");
    await a.wait(60);
    creationState(a, "entered");
    a.snap("end");
  };

  // F4: My Spaces' lists read before a creation was confirmed and answered after it (in both completion orders), then
  // the dialog's list, then reopening the conversation before and the created one.
  SCENARIOS.spaces_create_stale_lists_1280x800 = async function (a) {
    navLists();
    await a.wait(60);
    await until(function () { return navTree("side").querySelectorAll(".nav-space-toggle").length === 2; }, "side listed");
    navTree("side").querySelector(".nav-space-toggle").click();
    await until(function () { return navConv("side", 1); }, "conversations");
    a.respondWith(conversationAnswer(CONV_A, "Plan", "Plan"));
    navConv("side", 0).click();
    await until(function () { return !$("space-bar").hidden && text($("space-bar-title")) === "Plan"; }, "Plan");
    await a.wait(60);
    creationState(a, "in-plan");
    // 1. The Space's conversations are read again (the panel hidden and shown); that read is answered only after the
    //    creation is confirmed, with the list as it was before it.
    NAV_ANSWERS.conversations[SPACE_A] = { defer: "old-list" };
    $("spaces-side-toggle").click();
    $("spaces-side-toggle").click();
    await until(function () { return deferred["old-list"]; }, "old list asked");
    a.respondWith(createdConversation(CONV_NEW, null));
    $("space-new").click();
    await untilEntered(CONV_NEW);
    creationState(a, "created");
    NAV_ANSWERS.conversations[SPACE_A] = conversationsList([
      { id: CONV_NEW, title: null, message_count: 0, last_message_at: null, updated_at: AT }, PLAN_ROW,
      { id: CONV_B, title: "Budget", message_count: 2, last_message_at: AT, updated_at: AT }]);
    await a.settle("old-list", conversationsList([PLAN_ROW,
      { id: CONV_B, title: "Budget", message_count: 2, last_message_at: AT, updated_at: AT }]));
    await a.wait(60);
    creationState(a, "after-old-list");
    // 2. The Spaces list (with its counts) is read again; that read is answered only after the next creation is
    //    confirmed, with the count from before it.
    NAV_ANSWERS.spaces = { defer: "old-spaces" };
    $("spaces-side-toggle").click();
    $("spaces-side-toggle").click();
    await until(function () { return deferred["old-spaces"]; }, "old spaces asked");
    a.respondWith(createdConversation(CONV_NEW2, null));
    $("space-new").click();
    await untilEntered(CONV_NEW2);
    creationState(a, "created-2");
    var four = [{ id: CONV_NEW2, title: null, message_count: 0, last_message_at: null, updated_at: AT },
                { id: CONV_NEW, title: null, message_count: 0, last_message_at: null, updated_at: AT }, PLAN_ROW,
                { id: CONV_B, title: "Budget", message_count: 2, last_message_at: AT, updated_at: AT }];
    NAV_ANSWERS.spaces = spacesList([{ id: SPACE_A, name: "Research", conversation_count: 4, updated_at: AT },
                                     { id: SPACE_B, name: LONG_SPACE, conversation_count: 0, updated_at: AT }]);
    NAV_ANSWERS.conversations[SPACE_A] = { defer: "fresh-list" };
    await a.settle("old-spaces", spacesList([{ id: SPACE_A, name: "Research", conversation_count: 3, updated_at: AT },
                                             { id: SPACE_B, name: LONG_SPACE, conversation_count: 0, updated_at: AT }]));
    await a.wait(60);
    creationState(a, "after-old-spaces");
    NAV_ANSWERS.conversations[SPACE_A] = conversationsList(four);
    await until(function () { return deferred["fresh-list"]; }, "fresh list asked");
    await a.settle("fresh-list", conversationsList(four));
    await a.wait(60);
    creationState(a, "relisted");
    // 3. The Conversations dialog agrees.
    a.respondWith(conversationsList(four));
    $("space-conversations").click();
    await until(function () { return document.querySelectorAll("#spaces-list .spaces-item").length === 4; }, "dialog");
    await a.wait(40);
    creationState(a, "dialog");
    $("spaces-close").click();
    await a.wait(80);
    // 4. Reopening: the conversation before, then the first one created (read from the server: still empty).
    a.respondWith(conversationAnswer(CONV_A, "Plan", "Plan"));
    navTree("side").querySelector('[data-nav-key="c:' + SPACE_A + ':' + CONV_A + '"]').click();
    await until(function () { return text($("space-bar-title")) === "Plan" && document.querySelector("#thread .msg-user"); }, "Plan again");
    await a.wait(60);
    creationState(a, "reopened-plan");
    a.respondWith({ status: 200, json: { conversation: { id: CONV_NEW, title: null }, next_before_seq: null, messages: [] } });
    navTree("side").querySelector('[data-nav-key="c:' + SPACE_A + ':' + CONV_NEW + '"]').click();
    await untilEntered(CONV_NEW, "reopened new");
    await a.wait(60);
    creationState(a, "reopened-new");
    a.snap("end");
  };

  // F5: failures of the Space bar's New conversation (uncertain: a 5xx, no answer, an exception, an unreadable or
  // unexpected answer; confirmed: a 4xx) and of the dialog's: said in the Space's list through its refreshes, never
  // retried, the conversation on screen, its save status, the draft and the typed title kept; then it works.
  SCENARIOS.spaces_create_failures = async function (a) {
    await a.wait(60);
    await toPlan(a);
    a.type("Keep this draft");
    var plan = conversationsList([PLAN_ROW]);
    var listedAfter = function (label) {
      return until(function () {
        return $("spaces-dialog").open && text($("spaces-dialog-title")) === "Research" &&
          document.querySelector("#spaces-list .spaces-item") && !$("space-new").disabled;
      }, label);
    };
    var close = async function () { $("spaces-close").click(); await a.wait(80); };
    // An uncertain outcome (503): said, and still said once the list is read again.
    a.respondWith({ status: 503, json: { error: "service_unavailable" } }, plan);
    $("space-new").click();
    await listedAfter("after 503");
    await a.wait(40);
    creationState(a, "uncertain-503");
    a.respondWith(spacesList([{ id: SPACE_A, name: "Research", conversation_count: 1, updated_at: AT }]), plan);
    await a.spacesBack();
    await a.clickSpacesItem(0);
    await listedAfter("relisted");
    await a.wait(40);
    creationState(a, "uncertain-relisted");
    await close();
    // A confirmed refusal (409).
    a.respondWith({ status: 409, json: { error: "conversation_limit_reached" } }, plan);
    $("space-new").click();
    await listedAfter("after 409");
    await a.wait(40);
    creationState(a, "refused-409");
    await close();
    // No answer (a lost connection).
    a.respondWith({ reject: "Failed to fetch" }, plan);
    $("space-new").click();
    await listedAfter("after lost");
    await a.wait(40);
    creationState(a, "lost");
    await close();
    // An exception thrown at once by the request itself.
    a.respondWith({ throwNow: "HARNESS-THROWN" }, plan);
    $("space-new").click();
    await listedAfter("after thrown");
    await a.wait(40);
    creationState(a, "thrown");
    await close();
    // A 201 whose body cannot be read, then a 201 without a valid conversation.
    a.respondWith({ status: 201, bodyError: true }, plan);
    $("space-new").click();
    await listedAfter("after unreadable");
    await a.wait(40);
    creationState(a, "unreadable");
    await close();
    a.respondWith({ status: 201, json: { conversation: { id: "../../api/chat", title: "x" } } }, plan);
    $("space-new").click();
    await listedAfter("after malformed");
    await a.wait(40);
    creationState(a, "malformed");
    await close();
    // The dialog's New conversation with a title: refused (422), said, the title kept; then created with it.
    a.respondWith(plan, { status: 422, json: { error: "invalid_request" } });
    $("space-conversations").click();
    await listedAfter("dialog");
    await a.createInSpaces("Launch plan");
    await a.wait(40);
    creationState(a, "dialog-refused");
    a.respondWith(createdConversation(CONV_NEW, "Launch plan"));
    $("spaces-new").requestSubmit();
    await until(function () { return text($("space-bar-title")) === "Launch plan" && !$("spaces-dialog").open; }, "created");
    await a.wait(60);
    creationState(a, "created");
    a.respondWith(storedExchange(CONV_NEW));
    a.clickSend();
    await until(function () { return document.querySelector("#thread .msg-user"); }, "sent");
    await a.wait(80);
    creationState(a, "sent");
    a.snap("end");
  };

  // A message save still pending: New conversation does not interrupt or redirect it; once it is saved, the next
  // creation works and the next message goes to the new conversation.
  SCENARIOS.spaces_create_while_saving = async function (a) {
    await a.wait(60);
    await toPlan(a);
    a.respondWith({ defer: "save" });
    await a.send("Question for Plan");
    creationState(a, "saving");
    $("space-new").click();
    await a.wait(30);
    creationState(a, "new-while-saving");
    await a.settle("save", storedExchange(CONV_A, "Plan reply."));
    await until(function () { return $("space-save").getAttribute("data-state") === "saved"; }, "saved");
    creationState(a, "saved");
    a.respondWith(createdConversation(CONV_NEW, null));
    $("space-new").click();
    await untilEntered(CONV_NEW);
    creationState(a, "entered");
    a.respondWith(storedExchange(CONV_NEW, "New reply."));
    await a.send("Question for the new one");
    await until(function () { return $("space-save").getAttribute("data-state") === "saved"; }, "saved again");
    creationState(a, "sent-new");
    a.snap("end");
  };

  // Exit Space while a creation is pending: the late confirmation never enters it (it is listed in My Spaces, not
  // marked), and the temporary conversation can be used meanwhile.
  SCENARIOS.spaces_create_exit_while_pending_1280x800 = async function (a) {
    navLists();
    await a.wait(60);
    await until(function () { return navTree("side").querySelectorAll(".nav-space-toggle").length === 2; }, "side listed");
    navTree("side").querySelector(".nav-space-toggle").click();
    await until(function () { return navConv("side", 1); }, "conversations");
    a.respondWith(conversationAnswer(CONV_A, "Plan", "Plan"));
    navConv("side", 0).click();
    await until(function () { return !$("space-bar").hidden && text($("space-bar-title")) === "Plan"; }, "Plan");
    await a.wait(60);
    a.type("Draft after leaving");
    a.respondWith({ defer: "create" });
    $("space-new").click();
    await a.wait(20);
    creationState(a, "pending");
    await a.leaveSpace();
    await a.wait(40);
    creationState(a, "left");
    // The server lists it from now on (any read of the list after this sees it).
    NAV_ANSWERS.conversations[SPACE_A] = conversationsList([
      { id: CONV_NEW, title: null, message_count: 0, last_message_at: null, updated_at: AT }, PLAN_ROW,
      { id: CONV_B, title: "Budget", message_count: 2, last_message_at: AT, updated_at: AT }]);
    await a.settle("create", createdConversation(CONV_NEW, null));
    await a.wait(80);
    creationState(a, "late-created");
    a.respondWith(ok("A temporary answer.", "s-1"));
    a.clickSend();
    await until(function () { return document.querySelector("#thread .msg-user"); }, "temporary sent");
    await a.wait(80);
    creationState(a, "sent-temporary");
    a.snap("end");
  };

  // Another account signs in while a creation is pending: the guard is released, nothing is entered for either
  // account, and the late answer changes nothing.
  SCENARIOS.spaces_greeting_creation_account_switch = async function (a) {
    await settled();
    await toPlan(a);
    a.type("A draft for this account");
    a.respondWith({ defer: "create" });
    $("space-new").click();
    await a.wait(20);
    creationState(a, "pending");
    creationAccountSwitched = true;              // From now on the server names another account.
    setPageVisibility("hidden");
    setPageVisibility("visible");
    await settled();
    creationState(a, "switched");
    await a.settle("create", createdConversation(CONV_NEW, null));
    await a.wait(80);
    creationState(a, "late-answer");
    a.snap("end");
  };

  // ---- Spaces lifecycle completion (2026-12-05) ------------------------------------------------------------------------
  var BUDGET_ROW = { id: CONV_B, title: "Budget", message_count: 2, last_message_at: AT, updated_at: AT };
  function newRow(id, title) {
    return { id: id, title: title === undefined ? null : title, message_count: 0, last_message_at: null, updated_at: AT };
  }
  function dialogListed(label, count) {
    return until(function () {
      var items = document.querySelectorAll("#spaces-list .spaces-item").length;
      return $("spaces-dialog").open && text($("spaces-dialog-title")) === "Research" &&
        (count === undefined ? items > 0 : items === count) && text($("spaces-status")) !== "Loading…";
    }, label);
  }
  function untilUsers(n, label) {
    return until(function () { return document.querySelectorAll("#thread .msg-user").length === n; }, label);
  }
  async function toPlanSide(a) {
    navLists();
    await a.wait(60);
    await until(function () { return navTree("side").querySelectorAll(".nav-space-toggle").length === 2; }, "side listed");
    navTree("side").querySelector(".nav-space-toggle").click();
    await until(function () { return navConv("side", 1); }, "conversations");
    a.respondWith(conversationAnswer(CONV_A, "Plan", "Plan"));
    navConv("side", 0).click();
    await until(function () { return !$("space-bar").hidden && text($("space-bar-title")) === "Plan"; }, "Plan");
    await a.wait(60);
  }

  // An account check (the tab hidden and shown) while a creation is pending: the answer that arrives during the check
  // waits for the same account to be confirmed, then opens the new conversation (the draft goes there); a check
  // answered before the creation leaves it pending, and one request only is made.
  SCENARIOS.spaces_greeting_creation_reconfirm = async function (a) {
    await settled();
    await toPlan(a);
    a.type("Draft for the new conversation");
    a.respondWith({ defer: "create" });
    $("space-new").click();
    await a.wait(20);
    creationState(a, "pending");
    meHold = "me1";
    setPageVisibility("hidden");
    setPageVisibility("visible");
    await until(function () { return deferred.me1; }, "asked");
    meHold = null;
    creationState(a, "covered");
    await a.settle("create", createdConversation(CONV_NEW, null));
    await a.wait(60);
    creationState(a, "answered-while-covered");
    await a.settle("me1", ME_NAMED("FoxTrout"));
    await untilEntered(CONV_NEW);
    creationState(a, "confirmed");
    a.respondWith(storedExchange(CONV_NEW));
    a.clickSend();
    await untilUsers(1, "sent");
    await a.wait(80);
    creationState(a, "sent");
    a.respondWith({ defer: "create2" });
    $("space-new").click();
    await a.wait(20);
    meHold = "me2";
    setPageVisibility("hidden");
    setPageVisibility("visible");
    await until(function () { return deferred.me2; }, "asked again");
    meHold = null;
    await a.settle("me2", ME_NAMED("FoxTrout"));
    await a.wait(60);
    $("space-new").click();
    await a.wait(30);
    creationState(a, "reconfirmed-while-pending");
    await a.settle("create2", createdConversation(CONV_NEW2, null));
    await untilEntered(CONV_NEW2);
    creationState(a, "entered-2");
    a.snap("end");
  };

  // The account switched away from and back to (another window's notice) while a creation is pending: the account's
  // content leaves the page and comes back as it was; the creation is not waited for any more, but its request stays
  // the account's: no second request until its outcome is known and, being uncertain (its answer arrived after the
  // content was withheld), until the Space's list has been read again and shown.
  // Another tab's sign-in/sign-out notice, on the app's same-origin channel. The channel stays open for the page's life,
  // as another tab's does: an unreferenced one may be collected before its message is delivered.
  // The scenarios run under --virtual-time-budget: their timers and clocks are virtual, and virtual time runs ahead
  // whenever the page is idle. A BroadcastChannel message travels through the browser process in REAL time, so while
  // it is on its way virtual time can pass the whole of until()'s 3 s (measured: delivery seen 20 to 2740 virtual ms
  // after posting, and past 3000 in 1 of 200; the intermittent "never appeared: asked" / "account asked"). So the
  // notice is first seen delivered -- by a second channel of this page, open before it is posted, which receives what
  // the page's own channel receives -- while real round trips to the harness server hold virtual time (a pending fetch
  // pauses it); a few more let the page's channel take its copy. Only then does the scenario's virtual wait for the
  // page's question begin, unchanged. Not delivered after 400 round trips is reported as exactly that.
  var otherTab = null;
  var otherTabSeen = null;
  var otherTabDelivered = 0;
  function openOtherTab() {
    if (otherTab) return;
    otherTabSeen = new BroadcastChannel("kalillac-account");
    otherTabSeen.onmessage = function () { otherTabDelivered += 1; };
    otherTab = new BroadcastChannel("kalillac-account");
  }
  async function serverRoundTrip() {
    await serverFetch("/__harness__/tick", { cache: "no-store" });
  }
  async function announceFromOtherTab() {
    openOtherTab();
    var before = otherTabDelivered;
    otherTab.postMessage("auth-changed");
    for (var trips = 0; otherTabDelivered === before; trips++) {
      if (trips >= 400) throw new Error("HARNESS: the other tab's notice was not delivered");
      await serverRoundTrip();
    }
    for (var more = 0; more < 3; more++) await serverRoundTrip();
  }
  SCENARIOS.spaces_greeting_creation_return = async function (a) {
    openOtherTab();
    await settled();
    await toPlan(a);
    a.type("Draft kept for this account");
    a.respondWith({ defer: "create" });
    $("space-new").click();
    await a.wait(20);
    creationState(a, "pending");
    meHold = "me1";
    await announceFromOtherTab();
    await until(function () { return deferred.me1; }, "asked");
    meHold = null;
    creationState(a, "withheld");
    a.respondWith({ status: 200, json: { space: { id: SPACE_A, name: "Research" } } },
                  conversationAnswer(CONV_A, "Plan", "Plan"));
    await a.settle("me1", ME_NAMED("FoxTrout"));
    await until(function () {
      return !$("space-bar").hidden && text($("space-bar-title")) === "Plan" &&
        $("composer-input").value === "Draft kept for this account";
    }, "restored");
    await a.wait(60);
    creationState(a, "returned");
    a.respondWith(conversationsList([PLAN_ROW]));
    $("space-new").click();
    await dialogListed("refused while outstanding", 1);
    await a.wait(40);
    await a.createInSpaces("Another");
    creationState(a, "refused-while-outstanding");
    await a.settle("create", createdConversation(CONV_NEW, null));
    await a.wait(60);
    creationState(a, "first-answered");
    a.respondWith(conversationsList([newRow(CONV_NEW), PLAN_ROW]));
    await a.createInSpaces("");
    await dialogListed("reconciled", 2);
    await a.wait(40);
    creationState(a, "reconciled");
    a.respondWith(createdConversation(CONV_NEW2, null));
    await a.createInSpaces("");
    await untilEntered(CONV_NEW2);
    creationState(a, "created");
    a.respondWith(storedExchange(CONV_NEW2));
    a.clickSend();
    await untilUsers(1, "sent");
    await a.wait(80);
    creationState(a, "sent");
    a.snap("end");
  };

  // A stalled creation: after the bounded wait the request is aborted, the outcome is said as uncertain, the Space's
  // list is read again and shown, and the conversation on screen, its draft and its save status are as they were: the
  // message goes to it. Then New conversation creates (once, as asked).
  SCENARIOS.spaces_create_timeout = async function (a) {
    await a.wait(60);
    await toPlan(a);
    a.type("Still for Plan");
    a.respondWith({ defer: "create" });
    $("space-new").click();
    await a.wait(20);
    creationState(a, "pending");
    a.respondWith(conversationsList([PLAN_ROW]));
    await a.fireCreationTimeouts();
    await dialogListed("timed out", 1);
    await a.wait(40);
    creationState(a, "timed-out");
    $("spaces-close").click();
    await a.wait(80);
    a.respondWith(storedExchange(CONV_A, "Plan reply."));
    a.clickSend();
    await untilUsers(2, "sent to Plan");
    await a.wait(80);
    creationState(a, "sent-to-plan");
    a.respondWith(createdConversation(CONV_NEW, null));
    $("space-new").click();
    await untilEntered(CONV_NEW);
    creationState(a, "created");
    a.snap("end");
  };

  // The server confirms a creation after the wait ended: it is listed (My Spaces and the dialog), never opened. A later
  // creation's wait is not ended by that older answer; its own confirmation opens it.
  SCENARIOS.spaces_create_late_after_timeout_1280x800 = async function (a) {
    await toPlanSide(a);
    a.type("Draft through both");
    a.respondWith({ defer: "first", ignoreAbort: true });
    $("space-new").click();
    await a.wait(20);
    a.respondWith(conversationsList([PLAN_ROW, BUDGET_ROW]));
    await a.fireCreationTimeouts();
    await dialogListed("timed out", 2);
    await a.wait(40);
    creationState(a, "timed-out");
    // The server lists what it created from now on.
    NAV_ANSWERS.conversations[SPACE_A] = conversationsList([newRow(CONV_NEW), PLAN_ROW, BUDGET_ROW]);
    await a.settle("first", createdConversation(CONV_NEW, null));
    await a.wait(60);
    creationState(a, "first-late-in-dialog");
    $("spaces-close").click();
    await a.wait(80);
    a.respondWith({ defer: "second" });
    $("space-new").click();
    await a.wait(20);
    creationState(a, "second-pending");
    NAV_ANSWERS.conversations[SPACE_A] = conversationsList([newRow(CONV_NEW2), newRow(CONV_NEW), PLAN_ROW, BUDGET_ROW]);
    await a.settle("second", createdConversation(CONV_NEW2, null));
    await a.wait(100);
    creationState(a, "second-answered");
    await untilEntered(CONV_NEW2);
    await a.wait(60);
    creationState(a, "second-entered");
    a.respondWith(storedExchange(CONV_NEW2));
    a.clickSend();
    await untilUsers(1, "sent");
    await a.wait(80);
    creationState(a, "sent");
    a.snap("end");
  };

  // An older creation's late answer arriving while a newer one is pending: the newer wait stays.
  SCENARIOS.spaces_create_older_answer_1280x800 = async function (a) {
    await toPlanSide(a);
    a.type("Draft for the newer one");
    a.respondWith({ defer: "first", ignoreAbort: true });
    $("space-new").click();
    await a.wait(20);
    a.respondWith(conversationsList([PLAN_ROW, BUDGET_ROW]));
    await a.fireCreationTimeouts();
    await dialogListed("timed out", 2);
    $("spaces-close").click();
    await a.wait(80);
    a.respondWith({ defer: "second" });
    $("space-new").click();
    await a.wait(20);
    creationState(a, "second-pending");
    // The server lists what it created from now on.
    NAV_ANSWERS.conversations[SPACE_A] = conversationsList([newRow(CONV_NEW), PLAN_ROW, BUDGET_ROW]);
    await a.settle("first", createdConversation(CONV_NEW, null));
    await a.wait(60);
    a.respondWith(storedExchange(CONV_A, "Wrong conversation."));
    await a.pressEnter();
    a.clickSend();
    await a.wait(30);
    creationState(a, "older-answered");
    queue.length = 0;
    NAV_ANSWERS.conversations[SPACE_A] = conversationsList([newRow(CONV_NEW2), newRow(CONV_NEW), PLAN_ROW, BUDGET_ROW]);
    await a.settle("second", createdConversation(CONV_NEW2, null));
    await untilEntered(CONV_NEW2);
    await a.wait(60);
    creationState(a, "second-entered");
    a.snap("end");
  };

  // The Conversations dialog dismissed while its creation is pending, and the customer moves elsewhere: the wait ends
  // (the message box, its save status and Budget are usable), the Space bar's New conversation makes no second request
  // meanwhile, and the late confirmation lists the conversation without opening it; the message goes to Budget.
  SCENARIOS.spaces_create_dialog_dismissed_1280x800 = async function (a) {
    await toPlanSide(a);
    a.type("Draft for wherever I am");
    a.respondWith(conversationsList([PLAN_ROW, BUDGET_ROW]), { defer: "create" });
    $("space-conversations").click();
    await dialogListed("dialog", 2);
    await a.wait(40);
    await a.createInSpaces("Dialog title");
    creationState(a, "pending");
    $("spaces-close").click();
    await a.wait(80);
    creationState(a, "dismissed");
    a.respondWith(conversationsList([PLAN_ROW, BUDGET_ROW]));
    $("space-new").click();
    await dialogListed("bar refused", 2);
    await a.wait(40);
    creationState(a, "bar-refused");
    $("spaces-dialog").dispatchEvent(new Event("cancel", { cancelable: true }));
    $("spaces-dialog").close();
    await a.wait(80);
    a.respondWith(conversationAnswer(CONV_B, "Budget", "Budget"));
    navTree("side").querySelector('[data-nav-key="c:' + SPACE_A + ':' + CONV_B + '"]').click();
    await until(function () { return text($("space-bar-title")) === "Budget"; }, "Budget");
    await a.wait(60);
    creationState(a, "budget");
    NAV_ANSWERS.conversations[SPACE_A] = conversationsList([newRow(CONV_NEW, "Dialog title"), PLAN_ROW, BUDGET_ROW]);
    await a.settle("create", createdConversation(CONV_NEW, "Dialog title"));
    await a.wait(80);
    creationState(a, "late-created");
    a.respondWith(storedExchange(CONV_B, "Budget reply."));
    a.clickSend();
    await untilUsers(2, "sent to Budget");
    await a.wait(80);
    creationState(a, "sent-to-budget");
    a.snap("end");
  };

  // Escape (the dialog's cancel) while its creation is pending: the same as Close.
  SCENARIOS.spaces_create_dialog_escape = async function (a) {
    await a.wait(60);
    await toPlan(a);
    a.type("Draft for Plan");
    a.respondWith(conversationsList([PLAN_ROW]), { defer: "create" });
    $("space-conversations").click();
    await dialogListed("dialog", 1);
    await a.wait(40);
    await a.createInSpaces("");
    $("spaces-dialog").dispatchEvent(new Event("cancel", { cancelable: true }));
    $("spaces-dialog").close();
    await a.wait(80);
    creationState(a, "escaped");
    await a.settle("create", createdConversation(CONV_NEW, null));
    await a.wait(80);
    creationState(a, "late-created");
    a.respondWith(storedExchange(CONV_A, "Plan reply."));
    a.clickSend();
    await untilUsers(2, "sent to Plan");
    await a.wait(80);
    creationState(a, "sent-to-plan");
    a.snap("end");
  };

  // An exception while the outcome is being shown: the wait still ends (nothing stays disabled), and the uncertain
  // outcome is reconciled before another creation is made.
  SCENARIOS.spaces_create_exception_in_answer = async function (a) {
    await a.wait(60);
    await toPlan(a);
    a.type("Kept draft");
    var real = HTMLDialogElement.prototype.showModal;
    HTMLDialogElement.prototype.showModal = function () { throw new Error("HARNESS-SHOWMODAL"); };
    a.respondWith({ status: 503, json: { error: "database_unavailable" } });
    $("space-new").click();
    await a.wait(80);
    HTMLDialogElement.prototype.showModal = real;
    creationState(a, "thrown");
    a.respondWith(conversationsList([PLAN_ROW]));
    $("space-new").click();
    await dialogListed("reconciled", 1);
    await a.wait(40);
    creationState(a, "reconciled");
    $("spaces-close").click();
    await a.wait(80);
    a.respondWith(createdConversation(CONV_NEW, null));
    $("space-new").click();
    await untilEntered(CONV_NEW);
    creationState(a, "created");
    a.snap("end");
  };

  // Which answers are confirmed refusals (the server's own codes for what it refuses before writing) and which are
  // uncertain (any other 4xx, a proxy's page, a 408, 429 or 499).
  SCENARIOS.spaces_create_refusal_contract = async function (a) {
    await a.wait(60);
    await toPlan(a);
    a.type("Kept draft");
    var plan = conversationsList([PLAN_ROW]);
    var cases = [
      ["404-not_found", { status: 404, json: { error: "not_found" } }],
      ["404-html", { status: 404, body: "<html>Not Found</html>", contentType: "text/html" }],
      ["409-limit", { status: 409, json: { error: "conversation_limit_reached" } }],
      ["409-other", { status: 409, json: { error: "version_conflict" } }],
      ["403-origin", { status: 403, json: { error: "origin_rejected" } }],
      ["413-body", { status: 413, json: { error: "body_too_large" } }],
      ["422-invalid", { status: 422, json: { error: "invalid_request" } }],
      ["400-query", { status: 400, json: { error: "query_not_allowed" } }],
      ["408", { status: 408, json: { error: "request_timeout" } }],
      ["429", { status: 429, json: { error: "busy" } }],
      ["499", { status: 499, json: { error: "request_cancelled" } }],
      ["422-no-code", { status: 422, json: {} }]
    ];
    for (var i = 0; i < cases.length; i++) {
      a.respondWith(cases[i][1], plan);
      $("space-new").click();
      await dialogListed(cases[i][0], 1);
      await a.wait(40);
      creationState(a, cases[i][0]);
      $("spaces-close").click();
      await a.wait(80);
    }
    a.snap("end");
  };

  // ---- Targeted Spaces corrections (2026-12-06) -------------------------------------------------------------------
  // A Space of 51 conversations: the Spaces list counts them all; a first page lists 50 and points to the rest.
  function earlierRow(i) {
    return { id: "abcdef01-0000-4000-8000-" + ("000000000000" + i.toString(16)).slice(-12), title: "Earlier " + i,
             message_count: 2, last_message_at: AT, updated_at: AT };
  }
  function firstFifty() {
    var rows = [PLAN_ROW];
    for (var i = 1; i <= 49; i++) rows.push(earlierRow(i));
    return rows;
  }
  function pageWithMore(rows) { return { status: 200, json: { conversations: rows, next_cursor: "cursor-NEXT_1" } }; }
  function researchCounting(n) {
    return spacesList([{ id: SPACE_A, name: "Research", conversation_count: n, updated_at: AT }]);
  }
  function sideCount() {
    var badge = navTree("side").querySelector(".nav-count");
    return badge ? text(badge) : null;
  }
  async function toPlanPaged(a) {
    a.respondWith(researchCounting(51), pageWithMore(firstFifty()), conversationAnswer(CONV_A, "Plan", "Plan"));
    await a.clickSpaces();
    await a.clickSpacesItem(0);
    await a.clickSpacesItem(0);
    await until(function () { return !$("space-bar").hidden && text($("space-bar-title")) === "Plan"; }, "Plan");
  }

  // Codex's scenario: My Spaces' first page of the Space (50 of 51) is held, a conversation is created, then the page
  // is released. The created conversation stays listed and current, and the count is 52 (the Spaces list's 51, read
  // before the creation was sent, and the one created), also after the server's own count is read again.
  SCENARIOS.spaces_create_paginated_count_1280x800 = async function (a) {
    NAV_ANSWERS.spaces = researchCounting(51);
    NAV_ANSWERS.conversations[SPACE_A] = { defer: "page1" };
    await a.wait(60);
    await until(function () { return sideCount() === "51"; }, "counted");
    creationState(a, "counted");
    await toPlanPaged(a);
    await until(function () { return deferred.page1; }, "first page asked");
    await a.wait(40);
    a.type("For the new conversation");
    creationState(a, "page-held");
    // The server's count once CONV_NEW is created: what a Spaces read asked after its confirmation answers.
    NAV_ANSWERS.spaces = researchCounting(52);
    a.respondWith(createdConversation(CONV_NEW, null));
    $("space-new").click();
    await untilEntered(CONV_NEW);
    await a.wait(40);
    creationState(a, "created-page-held");
    await a.settle("page1", pageWithMore(firstFifty()));
    await until(function () { return navConv("side", 0); }, "page shown");
    await a.wait(60);
    creationState(a, "page-released");
    a.respondWith(storedExchange(CONV_NEW));
    a.clickSend();
    await untilUsers(1, "sent");
    await a.wait(80);
    creationState(a, "sent");
    NAV_ANSWERS.spaces = researchCounting(52);
    NAV_ANSWERS.conversations[SPACE_A] = pageWithMore([newRow(CONV_NEW)].concat(firstFifty().slice(0, 49)));
    $("spaces-side-toggle").click();
    $("spaces-side-toggle").click();
    await a.wait(150);
    creationState(a, "read-again");
    a.snap("end");
  };

  // The Spaces read behind the count overlaps a creation: answered while it is pending, with the server's count that
  // already includes it, and a first page that does not list it yet. Confirmed afterwards, the conversation is not
  // added on top of that count: the Spaces are read again, and the count stays 52 (never 53).
  SCENARIOS.spaces_create_count_overlap_1280x800 = async function (a) {
    NAV_ANSWERS.spaces = researchCounting(51);
    NAV_ANSWERS.conversations[SPACE_A] = pageWithMore(firstFifty());
    await a.wait(60);
    await until(function () { return sideCount() === "51"; }, "counted");
    await toPlanPaged(a);
    await until(function () { return navConv("side", 49); }, "first page shown");
    await a.wait(40);
    a.type("Overlapping draft");
    a.respondWith({ defer: "create" });
    $("space-new").click();
    await a.wait(20);
    creationState(a, "pending");
    NAV_ANSWERS.spaces = { defer: "overlap" };
    $("spaces-side-toggle").click();
    $("spaces-side-toggle").click();
    await until(function () { return deferred.overlap; }, "overlap asked");
    await a.settle("overlap", researchCounting(52));
    await a.wait(80);
    creationState(a, "overlap-answered");
    NAV_ANSWERS.spaces = researchCounting(52);
    NAV_ANSWERS.conversations[SPACE_A] = pageWithMore([newRow(CONV_NEW)].concat(firstFifty().slice(0, 49)));
    await a.settle("create", createdConversation(CONV_NEW, null));
    await untilEntered(CONV_NEW);
    await a.wait(150);
    creationState(a, "confirmed");
    a.snap("end");
  };

  // An uncertain creation whose reconciling read of the Space's list fails, by an HTTP failure and then by a rejected
  // request: the warning stays said beside the failure, with Try again for the list; the draft and Plan are kept and
  // nothing is created meanwhile (no automatic retry). Try again then reads it, and only then can another be created.
  SCENARIOS.spaces_create_uncertain_list_fails = async function (a) {
    await a.wait(60);
    await toPlan(a);
    a.type("Kept for Plan");
    function listReads() {
      return requests.filter(function (r) { return (r.method || "GET") === "GET" && /\/conversations\?limit=50$/.test(r.url); }).length;
    }
    a.respondWith({ status: 503, json: { error: "database_unavailable" } }, { status: 500, json: { error: "internal" } });
    $("space-new").click();
    function listFailed() {
      return $("spaces-dialog").open && text($("spaces-status")).indexOf("couldn't load") !== -1;
    }
    await until(listFailed, "list failed");
    await a.wait(40);
    creationState(a, "http-failed");
    a.respondWith({ reject: "network down" });
    await a.createInSpaces("");
    await until(function () { return listFailed() && listReads() === 3; }, "rejected");
    await a.wait(40);
    creationState(a, "rejected");
    a.respondWith(conversationsList([PLAN_ROW]));
    document.querySelector("#spaces-list .spaces-more-row button").click();
    await dialogListed("reconciled", 1);
    await a.wait(40);
    creationState(a, "reconciled");
    $("spaces-close").click();
    await a.wait(80);
    a.respondWith(storedExchange(CONV_A, "Plan reply."));
    a.clickSend();
    await untilUsers(2, "sent to Plan");
    await a.wait(80);
    creationState(a, "sent-to-plan");
    a.respondWith(createdConversation(CONV_NEW, null));
    $("space-new").click();
    await untilEntered(CONV_NEW);
    creationState(a, "created");
    a.snap("end");
  };

  // ---- Targeted deletion count correction (2026-12-06) ------------------------------------------------------------
  var EARLIER_1 = "abcdef01-0000-4000-8000-000000000001";
  var EARLIER_1_KEY = "c:" + SPACE_A + ":" + EARLIER_1;
  // The Space's first page once "Earlier 1" is deleted: 50 rows again (the next one moves up), more to come.
  function fiftyWithout1() {
    var rows = firstFifty().filter(function (r) { return r.id !== EARLIER_1; });
    rows.push(earlierRow(50));
    return rows;
  }
  function deletionState(a, label) {
    creationState(a, label);
    var state = steps[steps.length - 1];
    state.rows = conversationRows();
    state.deleteRequests = requests.filter(function (r) { return r.method === "DELETE"; }).map(function (r) {
      return r.method + " " + r.url;
    });
    state.asking = !!$("space-ask").open;
  }
  function toggleSide() {
    $("spaces-side-toggle").click();
    $("spaces-side-toggle").click();
  }
  // Plan open from a Space of 51 conversations (My Spaces counts 51, its first page shown), a draft typed, and the
  // Conversations dialog showing that Space's first page.
  async function researchDialog(a) {
    NAV_ANSWERS.spaces = researchCounting(51);
    NAV_ANSWERS.conversations[SPACE_A] = pageWithMore(firstFifty());
    await a.wait(60);
    await until(function () { return sideCount() === "51"; }, "counted");
    await toPlanPaged(a);
    await until(function () { return navConv("side", 49); }, "first page shown");
    await a.wait(40);
    a.type("Draft kept for Plan");
    a.respondWith(researchCounting(51), pageWithMore(firstFifty()));
    await a.clickSpaces();
    await a.clickSpacesItem(0);
    await until(function () { return conversationRows().length === 50; }, "dialog listed");
    await a.wait(40);
  }
  // Earlier 1 (not the open conversation) is deleted from the dialog; its DELETE answer is held as "delete".
  async function deleteEarlier1(a) {
    a.respondWith({ defer: "delete" });
    await conversationMenu(1, "Delete");
    await until(function () { return $("space-ask").open; }, "confirm delete");
    $("space-ask-confirm").click();
    await until(function () { return deferred.delete; }, "delete sent");
  }
  async function untilDeleted() {
    await until(function () { return text($("spaces-status")) === "Conversation deleted."; }, "deleted");
    await wait(80);
  }

  // Codex's first finding: the Spaces read behind the count is answered after the server committed the deletion but
  // before its 204 arrives (the count already leaves it out; My Spaces' re-read of the list is still on its way). The
  // 204 must not take it away again: the count is hidden and read again, and is 50, never 49.
  SCENARIOS.spaces_delete_count_read_committed_1280x800 = async function (a) {
    await researchDialog(a);
    await deleteEarlier1(a);
    deletionState(a, "pending");
    NAV_ANSWERS.spaces = researchCounting(50);
    NAV_ANSWERS.conversations[SPACE_A] = { defer: "relist" };
    toggleSide();
    await until(function () { return deferred.relist; }, "relist asked");
    await until(function () { return sideCount() === "50"; }, "committed count read");
    await a.wait(40);
    deletionState(a, "committed-read");
    NAV_ANSWERS.spaces = { defer: "reread" };
    await a.settle("delete", { status: 204, body: "" });
    await untilDeleted();
    deletionState(a, "deleted");
    if (deferred.reread) await a.settle("reread", researchCounting(50));
    await a.wait(80);
    deletionState(a, "reread");
    NAV_ANSWERS.spaces = researchCounting(50);
    await a.settle("relist", pageWithMore(fiftyWithout1()));
    await a.wait(80);
    deletionState(a, "relisted");
    // The dialog's next page (its cursor follows the first page read before the deletion): one row, Earlier 50.
    a.respondWith({ status: 200, json: { conversations: [earlierRow(50)], next_cursor: null } });
    var more = Array.prototype.filter.call(document.querySelectorAll("#spaces-list .spaces-more-row button"),
                                           function (b) { return text(b) === "Show more conversations"; })[0];
    if (more) more.click();
    await until(function () { return conversationRows().length === 50; }, "dialog's next page");
    await a.wait(40);
    deletionState(a, "next-page");
    a.snap("end");
  };

  // Codex's second finding: a Spaces read asked before the deletion is answered after its 204 with the total from
  // before it; a page of the Space's conversations asked before it arrives last and still lists it. Neither restores
  // the outdated count or the deleted conversation: that read is not applied but read again (50), the row stays gone.
  SCENARIOS.spaces_delete_count_read_stale_1280x800 = async function (a) {
    await researchDialog(a);
    NAV_ANSWERS.conversations[SPACE_A] = { defer: "relist" };
    toggleSide();
    await until(function () { return deferred.relist; }, "relist asked");
    NAV_ANSWERS.spaces = { defer: "before" };
    toggleSide();
    await until(function () { return deferred.before; }, "before asked");
    await a.wait(40);
    deletionState(a, "reads-pending");
    await deleteEarlier1(a);
    NAV_ANSWERS.spaces = { defer: "reread" };
    await a.settle("delete", { status: 204, body: "" });
    await untilDeleted();
    deletionState(a, "deleted");
    await a.settle("before", researchCounting(51));
    await a.wait(80);
    deletionState(a, "stale-answered");
    if (deferred.reread) await a.settle("reread", researchCounting(50));
    await a.wait(80);
    deletionState(a, "reread");
    NAV_ANSWERS.spaces = researchCounting(50);
    await a.settle("relist", pageWithMore(firstFifty()));
    await a.wait(80);
    deletionState(a, "stale-page");
    a.snap("end");
  };

  // A creation and a deletion overlapping one Spaces read: the read is asked before a conversation is created, the
  // created conversation is then deleted, and the read is answered last (with the server's total between the two).
  // The count is 52 after the creation, 51 after the deletion (added once, taken away once), and stays 51 when the
  // overlapping read arrives (not applied, read again) and when read again (never 52).
  SCENARIOS.spaces_create_delete_count_overlap_1280x800 = async function (a) {
    NAV_ANSWERS.spaces = researchCounting(51);
    NAV_ANSWERS.conversations[SPACE_A] = pageWithMore(firstFifty());
    await a.wait(60);
    await until(function () { return sideCount() === "51"; }, "counted");
    await toPlanPaged(a);
    await until(function () { return navConv("side", 49); }, "first page shown");
    await a.wait(40);
    NAV_ANSWERS.spaces = { defer: "span" };
    toggleSide();
    await until(function () { return deferred.span; }, "span asked");
    a.respondWith(createdConversation(CONV_NEW, null));
    $("space-new").click();
    await untilEntered(CONV_NEW);
    await a.wait(40);
    deletionState(a, "created");
    var withNew = [newRow(CONV_NEW)].concat(firstFifty().slice(0, 49));
    a.respondWith(researchCounting(52), pageWithMore(withNew));
    await a.clickSpaces();
    await a.clickSpacesItem(0);
    await until(function () { return conversationRows().length === 50; }, "dialog listed");
    await a.wait(40);
    a.respondWith({ defer: "delete" });
    await conversationMenu(0, "Delete");
    await until(function () { return $("space-ask").open; }, "confirm delete");
    $("space-ask-confirm").click();
    await until(function () { return deferred.delete; }, "delete sent");
    NAV_ANSWERS.spaces = { defer: "final" };
    NAV_ANSWERS.conversations[SPACE_A] = pageWithMore(firstFifty());
    await a.settle("delete", { status: 204, body: "" });
    await untilDeleted();
    deletionState(a, "deleted");
    await a.settle("span", researchCounting(52));
    await a.wait(80);
    deletionState(a, "span-answered");
    if (deferred.final) await a.settle("final", researchCounting(51));
    await a.wait(150);
    deletionState(a, "final");
    a.snap("end");
  };

  // A deletion whose answer never arrives (the request rejected): the server may or may not have made it, so the
  // count is hidden and the Spaces read again; nothing is sent again. Here the server had made it: 50.
  SCENARIOS.spaces_delete_count_unknown_outcome_1280x800 = async function (a) {
    await researchDialog(a);
    await deleteEarlier1(a);
    NAV_ANSWERS.spaces = { defer: "reread" };
    RECON.list = pageWithMore(fiftyWithout1());
    RECON.check = { defer: "check" };
    reconAnswers(SPACE_A);
    await a.settle("delete", { reject: "network down" });
    await until(function () { return text($("space-ask-error")) !== ""; }, "failed");
    await a.wait(80);
    deletionState(a, "failed");
    if (deferred.check) await a.settle("check", { status: 404, json: { error: "not_found" } });
    if (deferred.reread) await a.settle("reread", researchCounting(50));
    await a.wait(150);
    deletionState(a, "reread");
    a.snap("end");
  };

  // ---- Conversation state reconciliation (2026-12-06) -------------------------------------------------------------
  // My Spaces' background reads of a Space (fetch priority "low") answered from RECON: its list, or one conversation
  // read to settle a deletion not known to have been made (".../conversations/{id}?limit=1").
  var RECON = { list: null, check: null };
  function reconAnswers(spaceId) {
    NAV_ANSWERS.conversations[spaceId] = function (url) {
      return /\/conversations\/[^/?]+\?limit=1$/.test(url) ? RECON.check : RECON.list;
    };
  }
  function researchOf(n) {
    return spacesList([{ id: SPACE_A, name: "Research", conversation_count: n, updated_at: AT }]);
  }
  function researchAndOther(n) {
    return spacesList([{ id: SPACE_A, name: "Research", conversation_count: n, updated_at: AT },
                       { id: SPACE_B, name: "Notes", conversation_count: 0, updated_at: AT }]);
  }
  function reconState(a, label) {
    deletionState(a, label);
    var state = steps[steps.length - 1];
    var side = $("spaces-side-tree");
    state.sideNotes = side ? Array.prototype.map.call(side.querySelectorAll(".nav-note"), function (n) {
      return text(n).replace(/\s+/g, " ").trim();
    }) : [];
    state.sideRetries = side ? Array.prototype.map.call(side.querySelectorAll(".nav-retry"), function (b) {
      return [text(b), b.getAttribute("data-nav-key"), b.type];
    }) : [];
    state.dialogRetry = Array.prototype.filter.call(document.querySelectorAll("#spaces-list .spaces-more-row button"),
      function (b) { return text(b) === "Try again"; }).map(function (b) {
        return [text(b), b.getAttribute("aria-describedby"), b.type, b.disabled];
      });
    state.askError = text($("space-ask-error"));
    state.checks = navRequests.filter(function (r) { return /\/conversations\/[^/?]+\?limit=1$/.test(r.url); })
      .map(function (r) { return r.method + " " + r.url; });
    state.messagePosts = requests.filter(function (r) { return r.method === "POST" && /\/messages$/.test(r.url); })
      .map(function (r) { return r.url; });
  }
  function dialogTryAgain() {
    return Array.prototype.filter.call(document.querySelectorAll("#spaces-list .spaces-more-row button"),
                                       function (b) { return text(b) === "Try again"; })[0] || null;
  }
  async function sendToOpen(a, reply) {
    if ($("spaces-dialog").open) $("spaces-close").click();
    await a.wait(60);
    var before = requests.filter(function (r) { return r.method === "POST" && /\/messages$/.test(r.url); }).length;
    a.respondWith(storedExchange(CONV_A, reply || "Plan reply."));
    a.clickSend();
    await until(function () {
      return requests.filter(function (r) { return r.method === "POST" && /\/messages$/.test(r.url); }).length > before;
    }, "sent");
    await a.wait(80);
  }

  // Finding 1: a deletion not known to have been made (an error answer), in a Space whose whole list is loaded. No
  // count is shown -- not even the whole list's length -- until the conversation itself is read; an older list that
  // still holds it changes nothing; a failed read keeps it unknown, said with Try again in the dialog and My Spaces;
  // switching to another Space and back keeps it; the deletion is never sent again. Read as not found: 2.
  SCENARIOS.spaces_delete_uncertain_full_list_1280x800 = async function (a) {
    var rows = [PLAN_ROW, BUDGET_ROW, earlierRow(1)];
    NAV_ANSWERS.spaces = researchOf(3);
    RECON.list = conversationsList(rows);
    RECON.check = { defer: "check-unused" };
    reconAnswers(SPACE_A);
    await a.wait(60);
    await until(function () { return sideCount() === "3"; }, "counted");
    a.respondWith(researchOf(3), conversationsList(rows), conversationAnswer(CONV_A, "Plan", "Plan"));
    await a.clickSpaces();
    await a.clickSpacesItem(0);
    await a.clickSpacesItem(0);
    await until(function () { return !$("space-bar").hidden && text($("space-bar-title")) === "Plan"; }, "Plan");
    await until(function () { return navConv("side", 2); }, "side listed");
    await a.wait(40);
    a.type("Draft kept for Plan");
    a.respondWith(researchOf(3), conversationsList(rows));
    await a.clickSpaces();
    await a.clickSpacesItem(0);
    await until(function () { return conversationRows().length === 3; }, "dialog listed");
    await a.wait(40);
    reconState(a, "listed");
    // A read of the Space's list asked before the deletion, still on its way.
    RECON.list = { defer: "old-list" };
    toggleSide();
    await until(function () { return deferred["old-list"]; }, "old list asked");
    // The deletion: an error answer (the server had in fact deleted it).
    NAV_ANSWERS.spaces = researchOf(2);
    RECON.check = { defer: "check1" };
    a.respondWith({ status: 503, json: { error: "database_unavailable" } });
    await conversationMenu(2, "Delete");
    await until(function () { return $("space-ask").open; }, "confirm delete");
    $("space-ask-confirm").click();
    await until(function () { return text($("space-ask-error")) !== ""; }, "uncertain");
    await a.wait(60);
    reconState(a, "uncertain");
    $("space-ask-cancel").click();
    await a.wait(40);
    await a.settle("old-list", conversationsList(rows));
    await a.wait(80);
    reconState(a, "old-list");
    if (deferred.check1) await a.settle("check1", { reject: "network down" });
    await a.wait(80);
    reconState(a, "check-failed");
    // Another Space, then back: the list is read again, and so is the conversation (still failing).
    a.respondWith(researchAndOther(2), conversationsList([]));
    $("spaces-back").click();
    await until(function () { return document.querySelectorAll("#spaces-list .spaces-item").length === 2; }, "spaces");
    await a.clickSpacesItem(1);
    await until(function () { return text($("spaces-dialog-title")) === "Notes"; }, "other space");
    await a.wait(60);
    reconState(a, "other-space");
    RECON.check = { defer: "check2" };
    a.respondWith(researchAndOther(2), conversationsList(rows));
    $("spaces-back").click();
    await until(function () { return document.querySelectorAll("#spaces-list .spaces-item").length === 2; }, "spaces again");
    await a.clickSpacesItem(0);
    await until(function () { return conversationRows().length === 3; }, "back in Research");
    await a.wait(40);
    reconState(a, "rechecking");
    if (deferred.check2) await a.settle("check2", { status: 503, json: { error: "database_unavailable" } });
    await a.wait(60);
    reconState(a, "check-failed-2");
    // Try again (the dialog's): the list and the conversation are read again, nothing is deleted again.
    RECON.check = { defer: "check3" };
    a.respondWith(conversationsList([PLAN_ROW, BUDGET_ROW]));
    var again = dialogTryAgain();
    if (again) again.click();
    await until(function () { return conversationRows().length === 2; }, "list read again");
    await a.wait(40);
    // A read of My Spaces' list asked before the conversation is settled, answered after it (still holding it).
    RECON.list = { defer: "old-list-2" };
    toggleSide();
    await until(function () { return deferred["old-list-2"]; }, "old list 2 asked");
    reconState(a, "retried");
    if (deferred.check3) await a.settle("check3", { status: 404, json: { error: "not_found" } });
    await a.wait(120);
    reconState(a, "resolved");
    RECON.list = conversationsList([PLAN_ROW, BUDGET_ROW]);
    await a.settle("old-list-2", conversationsList(rows));
    await a.wait(80);
    reconState(a, "old-list-2");
    await sendToOpen(a);
    reconState(a, "sent");
    a.snap("end");
  };

  // Finding 2 (Codex's scenario): a creation's successful answer is held; a list read finds the created conversation;
  // it is deleted (204); the creation's answer is then released. It is never opened, listed, counted again or chosen:
  // Plan stays on screen with its draft, the creation's guard is released, Send goes to Plan, and the next New
  // conversation is created and opened. The count waits for the creation's answer (the deletion may be of its
  // conversation), then is 51: the creation added once, the deletion taken away once.
  SCENARIOS.spaces_create_late_after_deleted_1280x800 = async function (a) {
    NAV_ANSWERS.spaces = researchCounting(51);
    NAV_ANSWERS.conversations[SPACE_A] = pageWithMore(firstFifty());
    await a.wait(60);
    await until(function () { return sideCount() === "51"; }, "counted");
    await toPlanPaged(a);
    await until(function () { return navConv("side", 49); }, "first page shown");
    await a.wait(40);
    a.type("Draft kept for Plan");
    a.respondWith({ defer: "create" });
    $("space-new").click();
    await a.wait(40);
    reconState(a, "creating");
    a.respondWith(researchCounting(52), pageWithMore([newRow(CONV_NEW)].concat(firstFifty().slice(0, 49))));
    await a.clickSpaces();
    await a.clickSpacesItem(0);
    await until(function () { return conversationRows().length === 50; }, "found");
    await a.wait(40);
    reconState(a, "found");
    a.respondWith({ status: 204, body: "" });
    await conversationMenu(0, "Delete");
    await until(function () { return $("space-ask").open; }, "confirm delete");
    $("space-ask-confirm").click();
    await untilDeleted();
    reconState(a, "deleted");
    await a.settle("create", createdConversation(CONV_NEW, null));
    await a.wait(120);
    reconState(a, "late-created");
    await sendToOpen(a);
    reconState(a, "sent");
    // The server's state once CONV_NEW2 is created (a re-read of My Spaces asked after its confirmation shows it).
    NAV_ANSWERS.spaces = researchCounting(52);
    NAV_ANSWERS.conversations[SPACE_A] = pageWithMore([newRow(CONV_NEW2)].concat(firstFifty().slice(0, 49)));
    a.respondWith(createdConversation(CONV_NEW2, null));
    $("space-new").click();
    await untilEntered(CONV_NEW2);
    await a.wait(40);
    reconState(a, "created-again");
    a.snap("end");
  };

  // The same, with My Spaces' own Spaces read (asked when the Conversations dialog closed on Plan) answered only
  // after the creation was sent, with the server's count before it (51). That count may or may not include the
  // conversation being created, and the deletion may be of it: the deletion is not taken away from it (never 50);
  // the count is not shown until the creation's answer, then read again, and is 51.
  SCENARIOS.spaces_create_late_after_deleted_read_overlap_1280x800 = async function (a) {
    NAV_ANSWERS.spaces = researchCounting(51);
    NAV_ANSWERS.conversations[SPACE_A] = pageWithMore(firstFifty());
    await a.wait(60);
    await until(function () { return sideCount() === "51"; }, "counted");
    NAV_ANSWERS.spaces = { defer: "overlap" };
    await toPlanPaged(a);
    await until(function () { return deferred.overlap; }, "overlap asked");
    await until(function () { return navConv("side", 49); }, "first page shown");
    await a.wait(40);
    a.type("Draft kept for Plan");
    a.respondWith({ defer: "create" });
    $("space-new").click();
    await a.wait(40);
    reconState(a, "creating");
    NAV_ANSWERS.spaces = researchCounting(51);
    await a.settle("overlap", researchCounting(51));
    await a.wait(40);
    reconState(a, "overlap-answered");
    a.respondWith(researchCounting(52), pageWithMore([newRow(CONV_NEW)].concat(firstFifty().slice(0, 49))));
    await a.clickSpaces();
    await a.clickSpacesItem(0);
    await until(function () { return conversationRows().length === 50; }, "found");
    await a.wait(40);
    reconState(a, "found");
    a.respondWith({ status: 204, body: "" });
    await conversationMenu(0, "Delete");
    await until(function () { return $("space-ask").open; }, "confirm delete");
    $("space-ask-confirm").click();
    await untilDeleted();
    reconState(a, "deleted");
    await a.settle("create", createdConversation(CONV_NEW, null));
    await until(function () { return sideCount() === "51"; }, "read again");
    await a.wait(120);
    reconState(a, "late-created");
    a.snap("end");
  };

  // An answer that opens a conversation, asked before the conversation was deleted (204) and arriving after: it never
  // opens it. Plan stays on screen with its draft, and Send goes to Plan.
  SCENARIOS.spaces_open_late_after_deleted_1280x800 = async function (a) {
    await researchDialog(a);
    a.respondWith({ defer: "open" });
    await a.clickSpacesItem(1);
    await until(function () { return deferred.open; }, "opening");
    a.respondWith({ status: 204, body: "" });
    await conversationMenu(1, "Delete");
    await until(function () { return $("space-ask").open; }, "confirm delete");
    $("space-ask-confirm").click();
    await untilDeleted();
    NAV_ANSWERS.spaces = researchCounting(50);                       // The server's state since.
    NAV_ANSWERS.conversations[SPACE_A] = pageWithMore(fiftyWithout1());
    reconState(a, "deleted");
    await a.settle("open", conversationAnswer(EARLIER_1, "Earlier 1", "Earlier"));
    await a.wait(120);
    reconState(a, "late-open");
    await sendToOpen(a);
    reconState(a, "sent");
    a.snap("end");
  };

  // A deletion not known to have been made (no answer), deleted again by the customer (their own choice, never
  // automatic: 204), through a same-account check, then its conversation read as not found: counted once (50, never
  // 49), and Send goes to Plan.
  SCENARIOS.spaces_delete_uncertain_reconfirm_once_1280x800 = async function (a) {
    await researchDialog(a);
    RECON.list = pageWithMore(firstFifty());
    RECON.check = { defer: "check1" };
    reconAnswers(SPACE_A);
    a.respondWith({ reject: "network down" });
    await conversationMenu(1, "Delete");
    await until(function () { return $("space-ask").open; }, "confirm delete");
    $("space-ask-confirm").click();
    await until(function () { return text($("space-ask-error")) !== ""; }, "uncertain");
    await a.wait(60);
    reconState(a, "uncertain");
    NAV_ANSWERS.spaces = researchCounting(50);
    RECON.list = pageWithMore(fiftyWithout1());
    a.respondWith({ status: 204, body: "" });
    $("space-ask-confirm").click();
    await untilDeleted();
    reconState(a, "confirmed");
    meHold = "me1";
    setPageVisibility("hidden");
    setPageVisibility("visible");
    await until(function () { return deferred.me1; }, "account asked");
    meHold = null;
    await a.wait(40);
    reconState(a, "covered");
    await a.settle("me1", ME_NAMED("FoxTrout"));
    await a.wait(150);
    reconState(a, "reconfirmed");
    if (deferred.check1) await a.settle("check1", { status: 404, json: { error: "not_found" } });
    await a.wait(150);
    reconState(a, "checked");
    await sendToOpen(a);
    reconState(a, "sent");
    a.snap("end");
  };


  // ---- Active conversation deletion safety (2026-12-06) -----------------------------------------------------------
  // Plan (open, its draft typed) is deleted from the Conversations dialog; the DELETE's answer is held as "delete".
  async function deletePlan(a) {
    a.respondWith({ defer: "delete" });
    await conversationMenu(0, "Delete");
    await until(function () { return $("space-ask").open; }, "confirm delete");
    $("space-ask-confirm").click();
    await until(function () { return deferred.delete; }, "delete sent");
  }
  // The server's state once Plan is deleted.
  function serverWithoutPlan() {
    NAV_ANSWERS.spaces = researchCounting(50);
    var rows = firstFifty().filter(function (r) { return r.id !== CONV_A; });
    rows.push(earlierRow(50));
    NAV_ANSWERS.conversations[SPACE_A] = pageWithMore(rows);
  }
  function chatPosts() {
    return requests.filter(function (r) { return r.method === "POST" && r.url === "/api/chat"; }).length;
  }
  function spacePosts() {
    return requests.filter(function (r) { return r.method === "POST" && /\/messages$/.test(r.url); }).length;
  }
  function activeState(a, label) {
    reconState(a, label);
    var state = steps[steps.length - 1];
    state.navStatus = text($("spaces-side-status"));
    state.chatPosts = chatPosts();
    state.covered = document.documentElement.getAttribute("data-account-check");
    state.accountCheck = !$("account-check").hidden;
    state.notice = $("handoff-notice").hidden ? null : text($("handoff-notice-text"));
  }
  function cover(name) {
    meHold = name;
    setPageVisibility("hidden");
    setPageVisibility("visible");
    return until(function () { return deferred[name]; }, "account asked " + name).then(function () { meHold = null; });
  }
  // The message being sent from Plan (its draft), its answer held as "message".
  async function sendHeld(a) {
    if ($("spaces-dialog").open) $("spaces-close").click();
    await a.wait(60);
    a.respondWith({ defer: "message" });
    a.clickSend();
    await until(function () { return deferred.message; }, "message sent");
    await a.wait(40);
  }
  // Send, once more: wherever the page sends it now (never anywhere when it refuses).
  async function sendAgain(a, words) {
    if (words) a.type(words);
    var before = chatPosts() + spacePosts();
    a.respondWith(ok("Temporary reply."));
    a.clickSend();
    await until(function () { return chatPosts() + spacePosts() > before; }, "sent again");
    await a.wait(80);
  }

  // Codex's first finding: the open conversation's deletion is confirmed while the same account is being confirmed
  // again (the 204 first, then the account). Left once the account is confirmed: its draft stays, unsent; said in My
  // Spaces; Send never goes to the deleted conversation.
  SCENARIOS.spaces_delete_active_during_check_1280x800 = async function (a) {
    await researchDialog(a);
    await deletePlan(a);
    await cover("me1");
    await a.wait(40);
    activeState(a, "covered");
    serverWithoutPlan();
    await a.settle("delete", { status: 204, body: "" });
    await a.wait(120);
    activeState(a, "deleted-while-covered");
    await a.settle("me1", ME_NAMED("FoxTrout"));
    await a.wait(150);
    activeState(a, "reconfirmed");
    await sendAgain(a);
    activeState(a, "sent");
    a.snap("end");
  };

  // The other order: the account confirmed first, then the 204. Left at once.
  SCENARIOS.spaces_delete_active_after_check_1280x800 = async function (a) {
    await researchDialog(a);
    await deletePlan(a);
    await cover("me1");
    await a.settle("me1", ME_NAMED("FoxTrout"));
    await a.wait(150);
    activeState(a, "reconfirmed");
    serverWithoutPlan();
    await a.settle("delete", { status: 204, body: "" });
    await a.wait(120);
    activeState(a, "deleted");
    await sendAgain(a);
    activeState(a, "sent");
    a.snap("end");
  };

  // The account's content withheld (a change heard from another tab): the 204 reaches nothing on the page but is still
  // recorded; the same account's answer reads Plan again (a read answered before the deletion committed) and never
  // enters it. The draft is given back, unsent.
  SCENARIOS.spaces_delete_active_while_withheld_1280x800 = async function (a) {
    openOtherTab();
    await researchDialog(a);
    await deletePlan(a);
    meHold = "me1";
    await announceFromOtherTab();
    await until(function () { return deferred.me1; }, "account asked");
    meHold = null;
    await a.wait(40);
    activeState(a, "withheld");
    serverWithoutPlan();
    await a.settle("delete", { status: 204, body: "" });
    await a.wait(120);
    activeState(a, "deleted-while-withheld");
    a.respondWith({ status: 200, json: { space: { id: SPACE_A, name: "Research" } } },
                  conversationAnswer(CONV_A, "Plan", "Plan"));
    await a.settle("me1", ME_NAMED("FoxTrout"));
    await until(function () { return $("account-check").hidden; }, "account confirmed");
    await a.wait(150);
    activeState(a, "returned");
    await sendAgain(a);
    activeState(a, "sent");
    a.snap("end");
  };

  // Codex's second finding: the open conversation's deletion is confirmed while a message sent there is being answered
  // (the 204 first, then the message's answer). The request is neither stopped nor sent again; its answer never says
  // Saved; the conversation is left once it has ended; the next Send never goes to it.
  SCENARIOS.spaces_delete_active_while_sending_1280x800 = async function (a) {
    await researchDialog(a);
    await deletePlan(a);
    await sendHeld(a);
    activeState(a, "sending");
    serverWithoutPlan();
    await a.settle("delete", { status: 204, body: "" });
    await a.wait(120);
    activeState(a, "deleted-while-sending");
    await a.settle("message", storedExchange(CONV_A, "Plan reply."));
    await a.wait(150);
    activeState(a, "answered");
    await sendAgain(a, "Next message");
    activeState(a, "sent");
    a.snap("end");
  };

  // The other order: the message answered (and saved) first, then the 204: left at once.
  SCENARIOS.spaces_delete_active_after_sending_1280x800 = async function (a) {
    await researchDialog(a);
    await deletePlan(a);
    await sendHeld(a);
    await a.settle("message", storedExchange(CONV_A, "Plan reply."));
    await a.wait(120);
    activeState(a, "answered");
    serverWithoutPlan();
    await a.settle("delete", { status: 204, body: "" });
    await a.wait(120);
    activeState(a, "deleted");
    await sendAgain(a, "Next message");
    activeState(a, "sent");
    a.snap("end");
  };

  // Both at once: a message being answered, the account being confirmed again, the 204, then the message's answer
  // (under the cover: it cannot be left yet, and never says Saved), then the account: left.
  SCENARIOS.spaces_delete_active_sending_and_check_1280x800 = async function (a) {
    await researchDialog(a);
    await deletePlan(a);
    await sendHeld(a);
    await cover("me1");
    serverWithoutPlan();
    await a.settle("delete", { status: 204, body: "" });
    await a.wait(80);
    await a.settle("message", storedExchange(CONV_A, "Plan reply."));
    await a.wait(150);
    activeState(a, "answered-while-covered");
    await a.settle("me1", ME_NAMED("FoxTrout"));
    await a.wait(150);
    activeState(a, "reconfirmed");
    await sendAgain(a, "Next message");
    activeState(a, "sent");
    a.snap("end");
  };

  // Only the conversation deleted is left: another one's deletion confirmed while Plan's message is being answered
  // changes nothing for Plan (Saved, current, and the next Send goes to Plan).
  SCENARIOS.spaces_delete_active_other_while_sending_1280x800 = async function (a) {
    await researchDialog(a);
    await deleteEarlier1(a);
    await sendHeld(a);
    NAV_ANSWERS.spaces = researchCounting(50);
    NAV_ANSWERS.conversations[SPACE_A] = pageWithMore(fiftyWithout1());
    await a.settle("delete", { status: 204, body: "" });
    await a.wait(120);
    await a.settle("message", storedExchange(CONV_A, "Plan reply."));
    await a.wait(150);
    activeState(a, "answered");
    a.respondWith(storedExchange(CONV_A, "Plan again."));
    a.type("Next message");
    a.clickSend();
    await until(function () { return spacePosts() === 2; }, "sent to Plan");
    await a.wait(80);
    activeState(a, "sent");
    a.snap("end");
  };

  // ---- run ---------------------------------------------------------------------
  window.addEventListener("load", function () {
    var scenario = SCENARIOS[scenarioName];
    var finish = function (error) {
      window.__HARNESS_RESULT__ = {
        scenario: scenarioName,
        error: error || null,
        steps: steps,
        requests: requests,
        modeRequests: modeRequests,
        planRequests: planRequests,
        meRequests: meRequests,
        navRequests: navRequests,
        replacements: replacements,
        copied: copied,
        eraseTimers: eraseTimers.map(function (t) { return { cleared: t.cleared, fired: t.fired }; })
      };
    };

    if (!scenario) { finish("unknown scenario"); return; }

    Promise.resolve()
      .then(function () { return scenario(api); })
      .then(function () { finish(null); },
            function (e) { finish(String(e && e.message || e)); });
  });
})();
