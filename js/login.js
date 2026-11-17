/* ==========================================================================
   Sign-in page: signs in (then goes back to the page that sent you here),
   or sends a request for access that the admin approves.
   ========================================================================== */

(function () {
  "use strict";

  const dom = {
    tabs: $$("[role='tab']"),
    loginForm: $("#loginForm"),
    loginAlert: $("#loginAlert"),
    loginUsername: $("#loginUsername"),
    loginPassword: $("#loginPassword"),
    btnLogin: $("#btnLogin"),
    btnLoginLabel: $("#btnLoginLabel"),
    signupForm: $("#signupForm"),
    signupAlert: $("#signupAlert"),
    signupUsername: $("#signupUsername"),
    signupPassword: $("#signupPassword"),
    signupConfirm: $("#signupConfirm"),
    btnSignup: $("#btnSignup"),
    btnSignupLabel: $("#btnSignupLabel"),
    signupDone: $("#signupDone"),
    signupDoneName: $("#signupDoneName"),
    resetPanel: $("#resetPanel"),
    resetRequestForm: $("#resetRequestForm"),
    resetRequestAlert: $("#resetRequestAlert"),
    resetUsername: $("#resetUsername"),
    btnResetRequest: $("#btnResetRequest"),
    btnResetRequestLabel: $("#btnResetRequestLabel"),
    resetCodeBox: $("#resetCodeBox"),
    resetCodeValue: $("#resetCodeValue"),
    resetSetForm: $("#resetSetForm"),
    resetSetAlert: $("#resetSetAlert"),
    resetSetUsername: $("#resetSetUsername"),
    resetSetCode: $("#resetSetCode"),
    resetSetPassword: $("#resetSetPassword"),
    btnResetSet: $("#btnResetSet"),
    btnResetSetLabel: $("#btnResetSetLabel"),
  };

  /* The last password reset asked for from this browser: {username, code}. */
  const RESET_KEY = "amel-password-reset";

  function savedReset() {
    try {
      return JSON.parse(localStorage.getItem(RESET_KEY)) || null;
    } catch (_) {
      return null;
    }
  }

  function saveReset(value) {
    try {
      if (value) localStorage.setItem(RESET_KEY, JSON.stringify(value));
      else localStorage.removeItem(RESET_KEY);
    } catch (_) {
      /* storage blocked - the code is still shown on screen */
    }
  }

  function fillSavedReset() {
    const saved = savedReset();
    if (!saved) return;
    if (!dom.resetSetUsername.value) dom.resetSetUsername.value = saved.username;
    if (!dom.resetSetCode.value) dom.resetSetCode.value = saved.code;
  }

  const reduceMotion = window.matchMedia && window.matchMedia("(prefers-reduced-motion: reduce)").matches;
  const gsap = !reduceMotion && window.gsap ? window.gsap : null;

  function showAlert(container, message) {
    clear(container);
    if (!message) return;
    const node = el("div", { class: "alert" }, [icon("i-alert"), el("div", { class: "alert-body" }, message)]);
    container.append(node);
    timeMessage(node, MESSAGE_MS.alert, () => node.remove());
    if (gsap) gsap.fromTo(node, { x: -8 }, { x: 0, duration: 0.5, ease: "elastic.out(1, 0.35)", clearProps: "transform" });
  }

  /** Only ever goes back to a page of this app, never to another site. */
  function nextPage() {
    const next = new URLSearchParams(window.location.search).get("next") || "/";
    return next.startsWith("/") && !next.startsWith("//") && !next.startsWith("/\\") && !next.startsWith("/login.html") ? next : "/";
  }

  async function postJson(path, body) {
    const res = await request(path, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(body),
    });
    return res.json();
  }

  /* ================================ TABS ================================ */

  function selectTab(tab, focus = true) {
    dom.tabs.forEach((button) => {
      const on = button.dataset.tab === tab;
      button.setAttribute("aria-selected", String(on));
      button.classList.toggle("is-active", on);
    });
    const shown = { login: dom.loginForm, signup: dom.signupForm, reset: dom.resetPanel }[tab];
    dom.loginForm.hidden = tab !== "login";
    dom.signupForm.hidden = tab !== "signup";
    dom.resetPanel.hidden = tab !== "reset";
    dom.signupDone.hidden = true;
    [dom.loginAlert, dom.signupAlert, dom.resetRequestAlert, dom.resetSetAlert].forEach(clear);
    if (tab === "reset") fillSavedReset();
    if (gsap) gsap.fromTo(shown.children, { opacity: 0, y: 10 }, { opacity: 1, y: 0, duration: 0.4, stagger: 0.04, ease: "power3.out", clearProps: "transform,opacity" });
    if (focus) {
      const first = { login: dom.loginUsername, signup: dom.signupUsername, reset: dom.resetSetCode.value ? dom.resetSetPassword : dom.resetUsername }[tab];
      first.focus();
    }
    history.replaceState(null, "", tab === "login" ? window.location.pathname + window.location.search : `#${tab}`);
  }

  document.addEventListener("click", (event) => {
    const trigger = event.target.closest("[data-tab]");
    if (trigger) selectTab(trigger.dataset.tab);
  });

  /* ========================= SHOW / HIDE PASSWORD ========================= */

  $$("[data-reveal]").forEach((button) => {
    button.addEventListener("click", () => {
      const input = document.getElementById(button.dataset.reveal);
      const show = input.type === "password";
      input.type = show ? "text" : "password";
      input.classList.toggle("is-revealed", show);
      button.setAttribute("aria-pressed", String(show));
      button.setAttribute("aria-label", show ? "Hide password" : "Show password");
      button.querySelector("use").setAttribute("href", show ? "#i-eye-off" : "#i-eye");
      input.focus();
    });
  });

  /* ================================ SIGN IN ================================ */

  dom.loginForm.addEventListener("submit", async (event) => {
    event.preventDefault();
    const username = dom.loginUsername.value.trim();
    const password = dom.loginPassword.value;
    if (!username || !password) {
      showAlert(dom.loginAlert, "Enter your username and password.");
      (username ? dom.loginPassword : dom.loginUsername).focus();
      return;
    }
    dom.btnLogin.disabled = true;
    dom.btnLoginLabel.textContent = "Signing in…";
    try {
      await postJson("/api/auth/login", { username, password });
      dom.btnLoginLabel.textContent = "Welcome!";
      const go = () => window.location.replace(nextPage());
      if (gsap) gsap.to(".auth-card", { opacity: 0, y: -12, duration: 0.3, ease: "power2.in", onComplete: go });
      else go();
    } catch (error) {
      showAlert(dom.loginAlert, error.message);
      dom.loginPassword.select();
      dom.btnLogin.disabled = false;
      dom.btnLoginLabel.textContent = "Sign in";
    }
  });

  /* ============================ REQUEST ACCESS ============================ */

  dom.signupForm.addEventListener("submit", async (event) => {
    event.preventDefault();
    const username = dom.signupUsername.value.trim();
    const password = dom.signupPassword.value;
    // The same rules the server checks, so mistakes show at once.
    const problem = !username || !password ? ["Choose a username and a password.", username ? dom.signupPassword : dom.signupUsername]
      : !/^[A-Za-z0-9._-]{3,32}$/.test(username) ? ["The username needs 3 to 32 letters, numbers, dots, dashes or underscores, with no spaces.", dom.signupUsername]
      : password.length < 8 ? ["The password needs at least 8 characters.", dom.signupPassword]
      : password !== dom.signupConfirm.value ? ["The two passwords aren't the same.", dom.signupConfirm]
      : null;
    if (problem) {
      showAlert(dom.signupAlert, problem[0]);
      problem[1].focus();
      return;
    }
    dom.btnSignup.disabled = true;
    dom.btnSignupLabel.textContent = "Sending…";
    try {
      await postJson("/api/auth/signup", { username, password });
      dom.signupForm.hidden = true;
      dom.signupDoneName.textContent = username;
      dom.signupDone.hidden = false;
      dom.signupForm.reset();
      dom.loginUsername.value = username;
      if (gsap) {
        gsap.fromTo(dom.signupDone.children, { opacity: 0, y: 14 }, { opacity: 1, y: 0, duration: 0.5, stagger: 0.07, ease: "power3.out", clearProps: "transform,opacity" });
        gsap.fromTo(".auth-done-icon", { scale: 0.4, rotate: -30 }, { scale: 1, rotate: 0, duration: 0.7, ease: "back.out(2.2)", clearProps: "transform" });
      }
    } catch (error) {
      showAlert(dom.signupAlert, error.message);
    } finally {
      dom.btnSignup.disabled = false;
      dom.btnSignupLabel.textContent = "Send request";
    }
  });

  /* ============================ FORGOT PASSWORD ============================ */

  dom.resetRequestForm.addEventListener("submit", async (event) => {
    event.preventDefault();
    const username = dom.resetUsername.value.trim();
    if (!username) {
      showAlert(dom.resetRequestAlert, "Enter your username.");
      dom.resetUsername.focus();
      return;
    }
    dom.btnResetRequest.disabled = true;
    dom.btnResetRequestLabel.textContent = "Sending…";
    try {
      const { code } = await postJson("/api/auth/reset-request", { username });
      saveReset({ username, code });
      dom.resetCodeValue.textContent = code;
      dom.resetCodeBox.hidden = false;
      dom.resetSetUsername.value = username;
      dom.resetSetCode.value = code;
      if (gsap) gsap.fromTo(dom.resetCodeBox, { opacity: 0, scale: 0.95 }, { opacity: 1, scale: 1, duration: 0.5, ease: "back.out(2)", clearProps: "transform,opacity" });
    } catch (error) {
      showAlert(dom.resetRequestAlert, error.message);
    } finally {
      dom.btnResetRequest.disabled = false;
      dom.btnResetRequestLabel.textContent = "Send request to admin";
    }
  });

  dom.resetSetForm.addEventListener("submit", async (event) => {
    event.preventDefault();
    const username = dom.resetSetUsername.value.trim();
    const code = dom.resetSetCode.value.trim();
    const password = dom.resetSetPassword.value;
    if (!username || !code || !password) {
      showAlert(dom.resetSetAlert, "Fill in your username, the reset code and a new password.");
      return;
    }
    dom.btnResetSet.disabled = true;
    dom.btnResetSetLabel.textContent = "Saving…";
    try {
      await postJson("/api/auth/reset-complete", { username, code, new_password: password });
      saveReset(null);
      dom.resetSetForm.reset();
      dom.resetCodeBox.hidden = true;
      selectTab("login", false);
      dom.loginUsername.value = username;
      dom.loginPassword.focus();
      toast("success", "Password changed", "Sign in with your new password.");
    } catch (error) {
      showAlert(dom.resetSetAlert, error.message);
    } finally {
      dom.btnResetSet.disabled = false;
      dom.btnResetSetLabel.textContent = "Save new password";
    }
  });

  /* ================================ ENTRANCE ================================ */

  if (window.location.hash === "#signup") selectTab("signup", false);
  if (window.location.hash === "#reset") selectTab("reset", false);
  dom.loginUsername.focus({ preventScroll: true });

  if (gsap) {
    gsap.timeline({ defaults: { ease: "power3.out", duration: 0.8 } })
      .from(".auth-brand .brand, .auth-title, .auth-lead, .auth-points li, .auth-copy", { y: 24, opacity: 0, stagger: 0.08, clearProps: "transform,opacity" })
      .fromTo(".auth-title em", { "--underline": 0 }, { "--underline": 1, duration: 1, ease: "expo.out" }, "-=0.5")
      .from(".auth-card > *", { y: 20, opacity: 0, stagger: 0.06, clearProps: "transform,opacity" }, 0.15)
      .from(".auth-theme", { opacity: 0, duration: 0.5, clearProps: "opacity" }, 0.4);
    gsap.to(".auth-orb.is-red", { x: -60, y: 50, duration: 9, ease: "sine.inOut", yoyo: true, repeat: -1 });
    gsap.to(".auth-orb.is-blue", { x: 70, y: -40, duration: 11, ease: "sine.inOut", yoyo: true, repeat: -1 });
  }
})();
