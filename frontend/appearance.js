/* Kalillac appearance for the chat workspace: Light, Dark or System (Phase 4C.1).

   Loaded in <head>, before the stylesheets, so the page is drawn in the right appearance from its first frame:
   it sets data-theme ("light" or "dark", what is shown) and data-appearance (the choice: "light", "dark" or
   "system") on <html>, and the stylesheet does the rest.

   The choice is the only thing this file stores, and the only use of localStorage in the chat: one key,
   "kalillac.appearance", whose value is exactly "light" or "dark". System is the absence of the key, so a browser
   that never chose has nothing stored. It holds nothing about the visitor, an account or a conversation, and it is
   never sent anywhere: no request is made here. The site (site/src/appearance.ts) reads the same key, so the choice
   holds across the chat, the account pages and the legal pages of this browser. */
(function () {
  "use strict";

  var KEY = "kalillac.appearance";
  var root = document.documentElement;
  var media = typeof window.matchMedia === "function" ? window.matchMedia("(prefers-color-scheme: dark)") : null;
  // A choice this browser would not let the page store still holds for this page.
  var unsaved = null;

  function saved() {
    if (unsaved) return unsaved;
    try {
      var value = window.localStorage.getItem(KEY);
      return value === "light" || value === "dark" ? value : "system";
    } catch (e) {
      return "system";
    }
  }

  function shown(choice) {
    return choice === "system" ? (media && media.matches ? "dark" : "light") : choice;
  }

  function apply() {
    var choice = saved();
    root.setAttribute("data-theme", shown(choice));
    root.setAttribute("data-appearance", choice);
    var options = document.querySelectorAll("[data-appearance-choice]");
    for (var i = 0; i < options.length; i++) {
      var on = options[i].getAttribute("data-appearance-choice") === choice;
      options[i].setAttribute("aria-checked", on ? "true" : "false");
      options[i].tabIndex = on ? 0 : -1;
    }
  }

  function choose(choice) {
    if (choice !== "light" && choice !== "dark") choice = "system";
    unsaved = null;
    try {
      if (choice === "system") window.localStorage.removeItem(KEY);
      else window.localStorage.setItem(KEY, choice);
      if (saved() !== choice) unsaved = choice;
    } catch (e) {
      unsaved = choice;
    }
    apply();
  }

  apply();
  if (media) {
    if (typeof media.addEventListener === "function") media.addEventListener("change", apply);
    else if (typeof media.addListener === "function") media.addListener(apply);
  }
  // Another tab of this browser changed the choice.
  window.addEventListener("storage", function (event) {
    if (event.key === KEY || event.key === null) { unsaved = null; apply(); }
  });

  /* The control: a button in the footer opens a native modal dialog holding one radio group. Arrow keys move
     the choice, as in any radio group; Escape and Done close it and focus returns to the button. */
  function wire() {
    var opener = document.getElementById("appearance-btn");
    var dialog = document.getElementById("appearance-dialog");
    var done = document.getElementById("appearance-close");
    if (!opener || !dialog) return;
    var options = Array.prototype.slice.call(dialog.querySelectorAll("[data-appearance-choice]"));

    function close() {
      if (dialog.open && typeof dialog.close === "function") dialog.close();
      else dialog.removeAttribute("open");
    }

    opener.addEventListener("click", function () {
      apply();
      // The opener holds focus, so closing the dialog returns focus to it.
      opener.focus({ preventScroll: true });
      if (typeof dialog.showModal === "function") { if (!dialog.open) dialog.showModal(); }
      else dialog.setAttribute("open", "");
      var current = dialog.querySelector('[data-appearance-choice][aria-checked="true"]');
      if (current) current.focus();
    });
    if (done) done.addEventListener("click", close);
    dialog.addEventListener("click", function (event) { if (event.target === dialog) close(); });

    options.forEach(function (option, index) {
      option.addEventListener("click", function () {
        choose(option.getAttribute("data-appearance-choice"));
      });
      option.addEventListener("keydown", function (event) {
        var step = event.key === "ArrowRight" || event.key === "ArrowDown" ? 1
          : event.key === "ArrowLeft" || event.key === "ArrowUp" ? -1 : 0;
        if (!step) return;
        event.preventDefault();
        var next = options[(index + step + options.length) % options.length];
        choose(next.getAttribute("data-appearance-choice"));
        next.focus();
      });
    });
    apply();
  }

  if (document.readyState === "loading") document.addEventListener("DOMContentLoaded", wire);
  else wire();
})();
