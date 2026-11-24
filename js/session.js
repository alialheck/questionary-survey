/* ==========================================================================
   The signed-in user, on every app page: fills the user menu (name, dark
   mode, sign out), shows the admin's "Access" link with the number of
   requests waiting, and sends the browser back to the sign-in page as soon
   as the server says the session is over. Loaded right after the top bar,
   before the page's own scripts, so their fetch() calls go through the
   wrapper below.
   ========================================================================== */

(function () {
  "use strict";

  var realFetch = window.fetch.bind(window);

  function goToLogin() {
    window.location.href = "/login.html?next=" + encodeURIComponent(window.location.pathname + window.location.search);
  }

  window.fetch = function (input, init) {
    return realFetch(input, init).then(function (response) {
      var url = typeof input === "string" ? input : input && input.url;
      if (response.status === 401 && url && url.indexOf("/api/auth/") === -1) goToLogin();
      return response;
    });
  };

  var button = document.getElementById("userMenuButton");
  var list = document.getElementById("userMenuList");

  // ---- Who is signed in --------------------------------------------------------
  // Who is signed in, for pages that keep something per user in the browser.
  var tellUser;
  window.amelUser = new Promise(function (resolve) { tellUser = resolve; });

  function showUser(me) {
    tellUser(me);
    var initial = me.username.charAt(0).toUpperCase();
    document.getElementById("userAvatar").textContent = initial;
    document.getElementById("userName").textContent = me.username;
    document.getElementById("userMenuName").textContent = me.username;
    document.getElementById("userMenuRole").textContent = me.role === "admin" ? "Admin" : "Approved user";
    if (button) button.title = "Signed in as " + me.username;

    // Admin-only controls start hidden; the server refuses them for
    // everyone else anyway - this only keeps users from seeing dead buttons.
    if (me.role === "admin") {
      Array.prototype.forEach.call(document.querySelectorAll("[data-admin-only]"), function (node) {
        node.hidden = false;
      });
    }

    // Admin: "Access requests" in the profile menu, and a red dot on the
    // profile while anyone is waiting.
    var adminLink = document.getElementById("menuAdmin");
    if (adminLink && me.role === "admin") {
      adminLink.hidden = false;
      var count = document.getElementById("menuAdminCount");
      count.textContent = String(me.pending || "");
      count.hidden = !me.pending;
      document.getElementById("userDot").hidden = !me.pending;
      if (button) button.title = me.pending
        ? "Signed in as " + me.username + " - " + me.pending + " access " + (me.pending === 1 ? "request" : "requests") + " waiting"
        : "Signed in as " + me.username;
    }
    document.dispatchEvent(new CustomEvent("topbar:change"));
  }

  function loadUser() {
    return realFetch("/api/auth/me").then(function (response) {
      if (response.status === 401) return goToLogin();
      if (response.ok) return response.json().then(showUser);
    }).catch(function () { /* server unreachable - the page shows its own error */ });
  }

  loadUser();
  // The Access Requests page tells us when its numbers change.
  document.addEventListener("access:changed", loadUser);

  // ---- User menu ------------------------------------------------------------------
  if (!button || !list) return;

  function items() {
    return Array.prototype.slice.call(list.querySelectorAll('[role="menuitem"]'));
  }

  function open() {
    list.hidden = false;
    button.setAttribute("aria-expanded", "true");
    items()[0].focus();
  }

  function close(focusButton) {
    if (list.hidden) return;
    list.hidden = true;
    button.setAttribute("aria-expanded", "false");
    if (focusButton) button.focus();
  }

  button.addEventListener("click", function () {
    if (list.hidden) open();
    else close(false);
  });

  document.addEventListener("click", function (event) {
    if (!list.hidden && !event.target.closest("#userMenu")) close(false);
  });

  list.addEventListener("keydown", function (event) {
    var all = items();
    var index = all.indexOf(document.activeElement);
    if (event.key === "Escape") {
      event.preventDefault();
      close(true);
    } else if (event.key === "ArrowDown" || event.key === "ArrowUp") {
      event.preventDefault();
      var step = event.key === "ArrowDown" ? 1 : -1;
      all[(index + step + all.length) % all.length].focus();
    } else if (event.key === "Tab") {
      close(false);
    }
  });

  // ---- Change password --------------------------------------------------------
  // The popup is built here, so every page gets it without its own markup.
  var passwordModal = null;

  function buildPasswordModal() {
    var overlay = document.createElement("div");
    overlay.className = "modal-overlay";
    overlay.hidden = true;
    overlay.innerHTML =
      '<form class="modal" role="dialog" aria-modal="true" aria-labelledby="pwTitle" novalidate>' +
      '  <div class="modal-head"><div class="modal-head-text">' +
      '    <p class="modal-title" id="pwTitle">Change password</p>' +
      '    <p class="modal-sub">You stay signed in here. Anywhere else you\'re signed in is signed out.</p>' +
      '  </div></div>' +
      '  <div class="modal-body">' +
      '    <div class="pw-alert"></div>' +
      '    <div class="field"><label class="field-label" for="pwCurrent">Current password</label>' +
      '      <input class="logic-control" type="password" id="pwCurrent" autocomplete="current-password"></div>' +
      '    <div class="field"><label class="field-label" for="pwNew">New password</label>' +
      '      <input class="logic-control" type="password" id="pwNew" autocomplete="new-password">' +
      '      <p class="field-hint">At least 8 characters.</p></div>' +
      '  </div>' +
      '  <div class="modal-foot">' +
      '    <button type="button" class="btn btn-secondary btn-sm" data-pw-cancel>Cancel</button>' +
      '    <button type="submit" class="btn btn-primary btn-sm">Save password</button>' +
      '  </div>' +
      "</form>";
    document.body.appendChild(overlay);

    var form = overlay.querySelector("form");
    var alertBox = overlay.querySelector(".pw-alert");
    var current = overlay.querySelector("#pwCurrent");
    var next = overlay.querySelector("#pwNew");
    var save = overlay.querySelector('button[type="submit"]');

    function showError(message) {
      alertBox.innerHTML = "";
      if (!message) return;
      var box = document.createElement("div");
      box.className = "alert";
      box.textContent = message;
      alertBox.appendChild(box);
    }

    function hide() {
      overlay.hidden = true;
      form.reset();
      showError("");
      button.focus();
    }

    overlay.querySelector("[data-pw-cancel]").addEventListener("click", hide);
    overlay.addEventListener("click", function (event) { if (event.target === overlay) hide(); });
    overlay.addEventListener("keydown", function (event) { if (event.key === "Escape") hide(); });

    form.addEventListener("submit", function (event) {
      event.preventDefault();
      if (!current.value || !next.value) return showError("Fill in both passwords.");
      if (next.value.length < 8) return showError("The new password needs at least 8 characters.");
      save.disabled = true;
      realFetch("/api/auth/password", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ current_password: current.value, new_password: next.value }),
      }).then(function (response) {
        return response.json().catch(function () { return {}; }).then(function (body) {
          if (response.status === 401) return goToLogin();
          if (!response.ok) return showError(body.detail || "The password couldn't be changed.");
          hide();
          if (typeof window.toast === "function") window.toast("success", "Password changed");
          else window.alert("Password changed.");
        });
      }).catch(function () {
        showError("Cannot reach the server.");
      }).finally(function () {
        save.disabled = false;
      });
    });

    return {
      show: function () {
        overlay.hidden = false;
        current.focus();
      },
    };
  }

  document.getElementById("btnChangePassword").addEventListener("click", function () {
    close(false);
    if (!passwordModal) passwordModal = buildPasswordModal();
    passwordModal.show();
  });

  document.getElementById("btnLogout").addEventListener("click", function () {
    realFetch("/api/auth/logout", { method: "POST" }).finally(function () {
      window.location.href = "/login.html";
    });
  });
})();
