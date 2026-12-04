"use strict";
// The private owner dashboard (docs/OWNER_DASHBOARD.md). It calls only this origin's /admin/v1 JSON routes,
// keeps the tokens in these two variables (never in storage, cookies or the URL) and writes every value
// with textContent, never as markup.
(function () {
  var adminToken = "";
  var opsToken = "";
  var holdRevision = null;
  var API = "/admin/v1";

  function $(id) { return document.getElementById(id); }

  function setStatus(text) { $("status").textContent = text; }

  function clear(node) { while (node.firstChild) { node.removeChild(node.firstChild); } }

  function element(tag, text, cls) {
    var node = document.createElement(tag);
    if (text !== undefined && text !== null) { node.textContent = String(text); }
    if (cls) { node.className = cls; }
    return node;
  }

  // A JSON value as nested lists and tables: plain text only, depth-bounded.
  function render(value, depth) {
    depth = depth || 0;
    if (value === null || value === undefined) { return element("span", "none", "muted"); }
    if (typeof value !== "object") { return element("span", value, statusClass(value)); }
    if (depth > 6) { return element("span", "…", "muted"); }
    if (Array.isArray(value)) {
      if (value.length === 0) { return element("span", "none", "muted"); }
      if (value.every(function (v) { return v && typeof v === "object" && !Array.isArray(v); })) {
        return table(value, depth);
      }
      var list = element("ul");
      value.forEach(function (v) { var li = element("li"); li.appendChild(render(v, depth + 1)); list.appendChild(li); });
      return list;
    }
    var dl = element("dl");
    Object.keys(value).forEach(function (key) {
      dl.appendChild(element("dt", key.replace(/_/g, " ")));
      var dd = element("dd");
      dd.appendChild(render(value[key], depth + 1));
      dl.appendChild(dd);
    });
    return dl;
  }

  function table(rows, depth) {
    var columns = [];
    rows.forEach(function (row) { Object.keys(row).forEach(function (k) { if (columns.indexOf(k) < 0) { columns.push(k); } }); });
    var t = element("table");
    var head = element("tr");
    columns.forEach(function (c) { head.appendChild(element("th", c.replace(/_/g, " "))); });
    t.appendChild(head);
    rows.slice(0, 200).forEach(function (row) {
      var tr = element("tr");
      columns.forEach(function (c) { var td = element("td"); td.appendChild(render(row[c], depth + 1)); tr.appendChild(td); });
      t.appendChild(tr);
    });
    return t;
  }

  function statusClass(value) {
    var bad = ["unsafe", "unavailable", "critical", "failed", "not_encrypted", "volumes_not_encrypted", "past_due"];
    var warn = ["degraded", "unknown", "warning", "stale", "overdue", "encryption_unverifiable"];
    var good = ["ok", "volumes_encrypted", "healthy"];
    if (typeof value !== "string") { return ""; }
    if (bad.indexOf(value) >= 0) { return "bad"; }
    if (warn.indexOf(value) >= 0) { return "warn"; }
    if (good.indexOf(value) >= 0) { return "good"; }
    return "";
  }

  function show(id, title, value) {
    var panel = $(id);
    clear(panel);
    panel.appendChild(element("h3", title));
    panel.appendChild(render(value));
  }

  function request(path, options) {
    options = options || {};
    var headers = { "Authorization": "Bearer " + adminToken, "Accept": "application/json" };
    if (options.ops) { headers["X-Kalillac-Ops-Token"] = opsToken; }
    var init = { method: options.body ? "POST" : "GET", headers: headers, cache: "no-store",
                 credentials: "omit", redirect: "error", referrerPolicy: "no-referrer" };
    if (options.body) { headers["Content-Type"] = "application/json"; init.body = JSON.stringify(options.body); }
    return fetch(API + path, init).then(function (response) {
      return response.json().catch(function () { return { error: "invalid_response" }; }).then(function (body) {
        return { status: response.status, body: body };
      });
    }, function () { return { status: 0, body: { error: "server_unreachable" } }; });
  }

  function load(id, title, path, options) {
    return request(path, options).then(function (r) {
      show(id, title, r.status === 200 ? r.body : { error: r.body && r.body.error, http_status: r.status });
      return r;
    });
  }

  function loadHold() {
    return request("/spending-hold").then(function (r) {
      var body = r.body || {};
      if (r.status === 200 && typeof body.revision === "number") {
        holdRevision = body.revision;
        $("hold-state").textContent = body.paused ? "PAUSED (provider spending stopped)" : "not paused";
        $("hold-state").className = body.paused ? "bad" : "good";
      } else {
        holdRevision = null;
        $("hold-state").textContent = "unknown (" + (body.unavailable || body.error || r.status) + ")";
        $("hold-state").className = "warn";
      }
    });
  }

  function changeHold(pause) {
    if (holdRevision === null) { setStatus("The hold state is unknown; refresh first."); return; }
    var question = pause ? "Pause ALL provider spending now? Chat answers that need a provider will be refused."
                         : "Resume provider spending?";
    if (!window.confirm(question)) { return; }
    var path = pause ? "/spending-hold/pause" : "/spending-hold/resume";
    request(path, { body: { operation_id: crypto.randomUUID(), expected_revision: holdRevision } }).then(function (r) {
      setStatus("Spending hold: " + ((r.body && (r.body.outcome || r.body.error)) || ("HTTP " + r.status)));
      loadHold();
      load("finance", "Finance ledger, limits and latches", "/finance");
    });
  }

  function loadOps() {
    var docs = [["ops-health", "System health", "health"], ["ops-incidents", "Active incidents", "incidents"],
                ["ops-backup", "Backups", "backup"], ["ops-recovery", "Recovery readiness", "recovery"],
                ["ops-encryption", "Encryption at rest (volumes)", "encryption"], ["ops-release", "Release", "release"]];
    docs.forEach(function (d) {
      if (!opsToken) { show(d[0], d[1], { unavailable: "ops_token_not_entered" }); return; }
      load(d[0], d[1], "/operations/" + d[2], { ops: true });
    });
  }

  function refresh() {
    setStatus("Loading…");
    return request("/health").then(function (r) {
      if (r.status === 401) { setStatus("The admin token was refused."); $("dashboard").hidden = true; return; }
      if (r.status !== 200) { setStatus("The admin service answered " + r.status + "."); return; }
      $("dashboard").hidden = false;
      return Promise.all([
        load("revenue", "Revenue, provider cost and margin (estimate)", "/revenue"),
        load("overview", "Customers, usage and support (counts)", "/overview"),
        load("subscriptions", "Subscriptions", "/subscriptions/summary"),
        load("finance", "Finance ledger, limits and latches", "/finance"),
        load("anomalies", "Anomalies needing attention", "/anomalies"),
        load("billing-cases", "Billing cases needing review", "/billing-cases?status=open,acknowledged"),
        load("support-requests", "Unresolved support requests", "/support-requests?status=open,in_progress,waiting_on_customer"),
        loadHold()
      ]).then(function () {
        loadOps();
        $("loaded-at").textContent = "Loaded " + new Date().toISOString();
        setStatus("Loaded.");
      });
    });
  }

  document.addEventListener("DOMContentLoaded", function () {
    $("signin-form").addEventListener("submit", function (event) {
      event.preventDefault();
      adminToken = $("admin-token").value.trim();
      opsToken = $("ops-token").value.trim();
      $("admin-token").value = "";
      $("ops-token").value = "";
      refresh();
    });
    $("forget").addEventListener("click", function () {
      adminToken = ""; opsToken = ""; holdRevision = null;
      $("dashboard").hidden = true;
      setStatus("Tokens forgotten.");
    });
    $("refresh").addEventListener("click", refresh);
    $("hold-pause").addEventListener("click", function () { changeHold(true); });
    $("hold-resume").addEventListener("click", function () { changeHold(false); });
    $("account-form").addEventListener("submit", function (event) {
      event.preventDefault();
      var id = $("account-id").value.trim().toLowerCase();
      if (!/^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/.test(id)) { setStatus("Not an account id."); return; }
      load("account", "Account " + id, "/accounts/" + id);
    });
  });
}());
