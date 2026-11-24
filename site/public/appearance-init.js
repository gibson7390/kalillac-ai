/* Kalillac appearance, first frame (Phase 4C.1). Loaded in <head> before anything is drawn: it sets data-theme
   ("light" or "dark") and data-appearance (the choice) on <html> so the page never flashes the wrong appearance.
   The choice lives in one localStorage key, "kalillac.appearance", holding exactly "light" or "dark"; System is the
   absence of the key. This file only reads it. site/src/appearance.ts keeps it up to date afterwards. */
(function () {
  "use strict";
  var choice = "system";
  try {
    var value = window.localStorage.getItem("kalillac.appearance");
    if (value === "light" || value === "dark") choice = value;
  } catch (e) { /* System */ }
  var dark = choice === "dark" || (choice === "system" && typeof window.matchMedia === "function"
    && window.matchMedia("(prefers-color-scheme: dark)").matches);
  document.documentElement.setAttribute("data-theme", dark ? "dark" : "light");
  document.documentElement.setAttribute("data-appearance", choice);
})();
