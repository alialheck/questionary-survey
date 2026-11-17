/* ==========================================================================
   Access Requests page (admin only): approve or decline people who asked
   for access, and take access away again later.
   ========================================================================== */

(function () {
  "use strict";

  const dom = {
    alert: $("#adminAlert"),
    pendingList: $("#pendingList"),
    pendingCount: $("#pendingCountBadge"),
    approvedList: $("#approvedList"),
    approvedCount: $("#approvedCount"),
    declinedPanel: $("#declinedPanel"),
    declinedList: $("#declinedList"),
    btnRefresh: $("#btnRefreshUsers"),
    resetsPanel: $("#resetsPanel"),
    resetList: $("#resetList"),
    resetCount: $("#resetCountBadge"),
  };

  function showAlert(message) {
    clear(dom.alert);
    if (!message) return;
    const node = el("div", { class: "alert" }, [icon("i-alert"), el("div", { class: "alert-body" }, message)]);
    dom.alert.append(node);
    timeMessage(node, MESSAGE_MS.alert, () => node.remove());
  }

  /** "3 minutes ago", "yesterday", "12 Nov 2026". */
  function when(iso) {
    if (!iso) return "";
    const date = new Date(iso);
    const seconds = Math.round((Date.now() - date.getTime()) / 1000);
    if (seconds < 60) return "just now";
    if (seconds < 3600) return plural(Math.floor(seconds / 60), "minute") + " ago";
    if (seconds < 86400) return plural(Math.floor(seconds / 3600), "hour") + " ago";
    if (seconds < 2 * 86400) return "yesterday";
    return date.toLocaleDateString(undefined, { day: "numeric", month: "short", year: "numeric" });
  }

  function emptyState(title, text) {
    return el("li", { class: "state state-sm" }, [
      el("p", { class: "state-title", text: title }),
      el("p", { class: "state-text", text }),
    ]);
  }

  function actionButton(label, iconId, className, onClick) {
    return el("button", { type: "button", class: `btn btn-sm ${className}`, onClick }, [icon(iconId), el("span", { text: label })]);
  }

  function accountRow(user, meta, actions) {
    return el("li", { class: `account is-${user.status}` }, [
      el("span", { class: "user-avatar", "aria-hidden": "true", text: user.username.charAt(0).toUpperCase() }),
      el("div", { class: "account-info" }, [
        el("p", { class: "account-name" }, [
          user.username,
          user.role === "admin" ? el("span", { class: "badge badge-type", text: "Admin" }) : null,
        ]),
        el("p", { class: "account-meta", text: meta }),
      ]),
      actions.length ? el("div", { class: "account-actions" }, actions) : null,
    ]);
  }

  /* ================================ ACTIONS ================================ */

  async function act(user, verb) {
    const calls = {
      approve: [`/api/users/${user.id}/approve`, "POST", `${user.username} can sign in now.`],
      decline: [`/api/users/${user.id}/decline`, "POST", `${user.username}'s request was declined.`],
      remove: [`/api/users/${user.id}/decline`, "POST", `${user.username} can't sign in anymore.`],
      delete: [`/api/users/${user.id}`, "DELETE", `${user.username}'s request was deleted.`],
    };
    if (verb === "remove" && !window.confirm(`Take away ${user.username}'s access? They are signed out straight away.`)) return;
    if (verb === "delete" && !window.confirm(`Delete ${user.username}'s request? They can ask again from the sign-in page.`)) return;
    const [path, method, done] = calls[verb];
    try {
      await request(path, { method });
      toast("success", done);
      await load();
      document.dispatchEvent(new CustomEvent("access:changed"));
    } catch (error) {
      showAlert(error.message);
    }
  }

  async function decideReset(reset, verb) {
    try {
      await request(`/api/resets/${reset.id}/${verb}`, { method: "POST" });
      toast("success", verb === "approve"
        ? `${reset.username} can choose a new password now.`
        : `${reset.username}'s password reset was declined.`);
      await load();
      document.dispatchEvent(new CustomEvent("access:changed"));
    } catch (error) {
      showAlert(error.message);
    }
  }

  /* ================================ RENDER ================================ */

  function renderResets(resets) {
    const waiting = resets.filter((r) => r.status === "pending");
    dom.resetCount.textContent = String(waiting.length);
    dom.resetCount.classList.toggle("is-zero", waiting.length === 0);
    // Declined ones are only kept so the person gets a clear message.
    const shown = resets.filter((r) => r.status !== "declined");
    dom.resetsPanel.hidden = !shown.length;
    clear(dom.resetList);
    shown.forEach((reset) => {
      const row = { username: reset.username, status: reset.status === "pending" ? "pending" : "approved", role: "user" };
      if (reset.status === "pending") {
        dom.resetList.append(accountRow(row, `Forgot their password, asked ${when(reset.requested_at)}`, [
          actionButton("Decline", "i-x", "btn-secondary btn-danger-soft", () => decideReset(reset, "decline")),
          actionButton("Approve", "i-check", "btn-primary", () => decideReset(reset, "approve")),
        ]));
      } else {
        dom.resetList.append(accountRow(row, `Approved ${when(reset.decided_at)} - waiting for them to choose a new password`, [
          actionButton("Cancel", "i-x", "btn-ghost btn-danger-soft", () => decideReset(reset, "decline")),
        ]));
      }
    });
  }

  function render(users) {
    const pending = users.filter((u) => u.status === "pending");
    const approved = users.filter((u) => u.status === "approved");
    const declined = users.filter((u) => u.status === "declined");

    dom.pendingCount.textContent = String(pending.length);
    dom.pendingCount.classList.toggle("is-zero", pending.length === 0);
    dom.approvedCount.textContent = `${approved.length} ${approved.length === 1 ? "person" : "people"}`;

    clear(dom.pendingList);
    if (!pending.length) {
      dom.pendingList.append(emptyState("No requests waiting", "New requests from the sign-in page show up here."));
    }
    pending.forEach((user) => {
      dom.pendingList.append(accountRow(user, `Asked for access ${when(user.requested_at)}`, [
        actionButton("Decline", "i-x", "btn-secondary btn-danger-soft", () => act(user, "decline")),
        actionButton("Approve", "i-check", "btn-primary", () => act(user, "approve")),
      ]));
    });

    clear(dom.approvedList);
    approved.forEach((user) => {
      const meta = user.role === "admin"
        ? "Full access, manages access requests"
        : `Approved ${when(user.decided_at)}${user.decided_by ? ` by ${user.decided_by}` : ""}`;
      dom.approvedList.append(accountRow(user, meta, user.role === "admin" ? [] : [
        actionButton("Remove access", "i-x", "btn-secondary btn-danger-soft", () => act(user, "remove")),
      ]));
    });

    clear(dom.declinedList);
    dom.declinedPanel.hidden = !declined.length;
    declined.forEach((user) => {
      dom.declinedList.append(accountRow(user, `Declined ${when(user.decided_at)}${user.decided_by ? ` by ${user.decided_by}` : ""}`, [
        actionButton("Delete", "i-trash", "btn-ghost btn-danger-soft", () => act(user, "delete")),
        actionButton("Approve", "i-check", "btn-secondary", () => act(user, "approve")),
      ]));
    });
  }

  async function load() {
    const res = await request("/api/users");
    const data = await res.json();
    render(data.users);
    renderResets(data.resets || []);
  }

  dom.btnRefresh.addEventListener("click", async () => {
    try {
      await load();
      document.dispatchEvent(new CustomEvent("access:changed"));
    } catch (error) {
      showAlert(error.message);
    }
  });

  load().catch((error) => showAlert(error.message));
})();
