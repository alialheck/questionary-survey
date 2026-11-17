/* ==========================================================================
   Dark mode toggle. The actual theme is applied as early as possible by a
   tiny inline script in each page's <head> (before first paint, to avoid a
   flash of the wrong theme) - this file only wires up the button once the
   DOM is ready. No dependency on common.js, since js/app.js doesn't load it.
   ========================================================================== */

(function () {
  "use strict";

  var STORAGE_KEY = "amel-theme";

  function setStoredTheme(theme) {
    try {
      localStorage.setItem(STORAGE_KEY, theme);
    } catch (_) {
      /* private browsing / storage disabled - theme just won't persist */
    }
  }

  function currentTheme() {
    return document.documentElement.getAttribute("data-theme") === "dark" ? "dark" : "light";
  }

  function sync(button) {
    var isDark = currentTheme() === "dark";
    button.setAttribute("aria-pressed", isDark ? "true" : "false");
    button.title = isDark ? "Switch to light mode" : "Switch to dark mode";
    var label = button.querySelector(".btn-label");
    if (label) label.textContent = isDark ? "Light mode" : "Dark mode";
  }

  function init() {
    var button = document.getElementById("btnThemeToggle");
    if (!button) return;
    sync(button);
    button.addEventListener("click", function () {
      var next = currentTheme() === "dark" ? "light" : "dark";
      document.documentElement.setAttribute("data-theme", next);
      setStoredTheme(next);
      sync(button);
    });
  }

  if (document.readyState === "loading") {
    document.addEventListener("DOMContentLoaded", init);
  } else {
    init();
  }
})();
