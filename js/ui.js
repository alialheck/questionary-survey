/* ==========================================================================
   Motion and finishing touches shared by every page: Lenis smooth
   scrolling, the sliding nav pill, the top bar's scroll state and progress
   line, the GSAP entrance animation, panels easing in when they appear,
   counting-up stats and click ripples. Everything here is optional - the
   pages work the same without it (or with reduced motion turned on).
   ========================================================================== */

(function () {
  "use strict";

  var root = document.documentElement;
  var reduceMotion = window.matchMedia && window.matchMedia("(prefers-reduced-motion: reduce)").matches;
  var gsap = !reduceMotion && window.gsap ? window.gsap : null;

  // ---- Smooth scrolling ----------------------------------------------------
  // Anything that scrolls by itself (question lists, tables, popups) keeps
  // its own native scrolling instead of moving the page.
  function scrollsByItself(node) {
    if (node === document.body || node === root) return false;
    if (node.classList.contains("modal-overlay")) return true;
    var style = getComputedStyle(node);
    var y = /(auto|scroll)/.test(style.overflowY) && node.scrollHeight > node.clientHeight + 1;
    var x = /(auto|scroll)/.test(style.overflowX) && node.scrollWidth > node.clientWidth + 1;
    return y || x;
  }

  if (window.Lenis && !reduceMotion) {
    var lenis = new window.Lenis({ duration: 1.1, smoothWheel: true, prevent: scrollsByItself });
    if (gsap) {
      gsap.ticker.add(function (time) { lenis.raf(time * 1000); });
      gsap.ticker.lagSmoothing(0);
    } else {
      var raf = function (time) { lenis.raf(time); requestAnimationFrame(raf); };
      requestAnimationFrame(raf);
    }
  }

  // ---- Top bar: shadow once scrolled, progress line -----------------------
  var topbar = document.querySelector(".topbar");
  var progress = document.querySelector(".scroll-progress");

  function onScroll() {
    var y = window.scrollY;
    if (topbar) topbar.classList.toggle("is-scrolled", y > 4);
    if (progress) {
      var max = root.scrollHeight - window.innerHeight;
      progress.style.transform = "scaleX(" + (max > 0 ? Math.min(1, y / max) : 0) + ")";
    }
  }
  window.addEventListener("scroll", onScroll, { passive: true });
  window.addEventListener("resize", onScroll);
  onScroll();

  // ---- Nav pill: sits under the current page, follows the mouse -----------
  // When the names don't all fit on one line (narrow window, or the admin's
  // extra link), the top bar goes icon-only.
  function fitTopbar() {
    var inner = topbar && topbar.querySelector(".topbar-inner");
    if (!inner) return;
    topbar.classList.remove("is-compact");
    if (window.innerWidth > 560 && inner.scrollWidth > inner.clientWidth + 1) topbar.classList.add("is-compact");
  }

  function initNav() {
    fitTopbar();
    var nav = document.querySelector(".nav");
    var pill = nav && nav.querySelector(".nav-pill");
    var current = nav && nav.querySelector('[aria-current="page"]');
    if (!pill || !current) return;
    var links = Array.prototype.slice.call(nav.querySelectorAll(".nav-link"));

    function moveTo(link, instant) {
      if (instant) pill.style.transition = "none";
      pill.style.width = link.offsetWidth + "px";
      pill.style.transform = "translateX(" + link.offsetLeft + "px)";
      links.forEach(function (l) { l.classList.toggle("is-under", l === link); });
      if (instant) {
        void pill.offsetWidth;
        pill.style.transition = "";
      }
    }

    moveTo(current, true);
    nav.classList.add("has-pill");
    links.forEach(function (link) {
      link.addEventListener("mouseenter", function () { moveTo(link); });
      link.addEventListener("focus", function () { moveTo(link); });
    });
    nav.addEventListener("mouseleave", function () { moveTo(current); });
    nav.addEventListener("focusout", function (event) {
      if (!nav.contains(event.relatedTarget)) moveTo(current);
    });
    function refit() {
      links = Array.prototype.slice.call(nav.querySelectorAll(".nav-link"));
      fitTopbar();
      moveTo(current, true);
    }
    window.addEventListener("resize", refit);
    document.addEventListener("topbar:change", refit);
    if (document.fonts && document.fonts.ready) document.fonts.ready.then(refit);
  }
  initNav();

  // ---- Click ripple ----------------------------------------------------------
  document.addEventListener("pointerdown", function (event) {
    var target = event.target.closest && event.target.closest(".btn, .nav-link");
    if (!target || target.disabled || reduceMotion) return;
    var rect = target.getBoundingClientRect();
    var size = Math.max(rect.width, rect.height) * 2;
    var ripple = document.createElement("span");
    ripple.className = "ripple";
    ripple.setAttribute("aria-hidden", "true");
    ripple.style.width = ripple.style.height = size + "px";
    ripple.style.left = event.clientX - rect.left - size / 2 + "px";
    ripple.style.top = event.clientY - rect.top - size / 2 + "px";
    target.appendChild(ripple);
    ripple.addEventListener("animationend", function () { ripple.remove(); });
  });

  // ---- Theme switch: colors glide, the icon spins in ----------------------
  var themeButton = document.getElementById("btnThemeToggle");
  if (themeButton) {
    themeButton.addEventListener("click", function () {
      root.classList.add("theme-switching");
      setTimeout(function () { root.classList.remove("theme-switching"); }, 400);
      if (gsap) {
        gsap.fromTo(themeButton.querySelectorAll("svg"), { rotate: -90, scale: 0.6 }, { rotate: 0, scale: 1, duration: 0.5, ease: "back.out(2)" });
      }
    }, true);
  }

  if (!gsap) {
    root.classList.remove("is-booting");
    return;
  }

  // ---- Entrance --------------------------------------------------------------
  function visible(selector) {
    return Array.prototype.filter.call(document.querySelectorAll(selector), function (node) {
      return node.offsetParent !== null;
    });
  }

  var done = { clearProps: "transform,opacity" };
  var intro = gsap.timeline({ defaults: { ease: "power3.out", duration: 0.7 } });
  intro
    .from(".topbar-inner > *", Object.assign({ y: -14, opacity: 0, stagger: 0.07, duration: 0.6 }, done))
    .from(".hero .eyebrow, .hero-title, .hero-lead", Object.assign({ y: 20, opacity: 0, stagger: 0.08 }, done), "-=0.4")
    .fromTo(".hero-title em", { "--underline": 0 }, { "--underline": 1, duration: 0.9, ease: "expo.out" }, "-=0.35")
    .from(visible(".page .steps, .page .alert, .page .panel"), Object.assign({ y: 28, opacity: 0, stagger: 0.08 }, done), "-=0.75")
    .from(".footer", { opacity: 0, duration: 0.5, clearProps: "opacity" }, "-=0.4");
  root.classList.remove("is-booting");

  // ---- Panels and files ease in when they appear ----------------------------
  var REVEAL = ".panel, .scoring-section, .upload-file, .upload-file-list, .score-file-section, .stat-grid, .bulk-action";
  new MutationObserver(function (records) {
    records.forEach(function (record) {
      var node = record.target;
      if (record.oldValue === null || node.hidden || !node.matches(REVEAL)) return;
      gsap.fromTo(node, { opacity: 0, y: 14 }, Object.assign({ opacity: 1, y: 0, duration: 0.5, ease: "power3.out" }, done));
    });
  }).observe(document.body, { subtree: true, attributes: true, attributeFilter: ["hidden"], attributeOldValue: true });

  // ---- Stats count up, counters pop -----------------------------------------
  var written = new WeakMap();
  var tweens = new WeakMap();

  function countUp(node) {
    var text = node.textContent.trim();
    if (text === written.get(node)) return;
    var value = Number(text.replace(/,/g, ""));
    if (!isFinite(value) || value <= 0) return;
    if (tweens.get(node)) tweens.get(node).kill();
    var counter = { value: 0 };
    tweens.set(node, gsap.to(counter, {
      value: value,
      duration: 1,
      ease: "power2.out",
      onUpdate: function () {
        var shown = String(Math.round(counter.value));
        written.set(node, shown);
        node.textContent = shown;
      },
      onComplete: function () {
        written.set(node, text);
        node.textContent = text;
      },
    }));
  }

  function pop(node) {
    gsap.fromTo(node, { scale: 1.3 }, { scale: 1, duration: 0.45, ease: "back.out(3)", clearProps: "transform" });
  }

  document.querySelectorAll(".stat-tile-value").forEach(function (node) {
    new MutationObserver(function () { countUp(node); }).observe(node, { childList: true, characterData: true, subtree: true });
  });
  document.querySelectorAll(".badge-count").forEach(function (node) {
    new MutationObserver(function () { pop(node); }).observe(node, { childList: true, characterData: true, subtree: true });
  });
})();
