/* ==========================================================================
   Kobo account page: link the signed-in person's own KoboToolbox account
   (their API key goes to the server once and never comes back).
   ========================================================================== */

(function () {
  "use strict";

  const dom = {
    alert: $("#koboAlert"),
    panel: $("#statusPanel"),
    status: $("#koboStatus"),
    btnUnlink: $("#btnUnlink"),
    form: $("#koboForm"),
    server: $("#koboServer"),
    keyLink: $("#koboKeyLink"),
    key: $("#koboKey"),
    btnLink: $("#btnLink"),
  };
  let linked = false;

  function showAlert(message) {
    clear(dom.alert);
    if (!message) return;
    const node = el("div", { class: "alert" }, [icon("i-alert"), el("div", { class: "alert-body" }, message)]);
    dom.alert.append(node);
    timeMessage(node, MESSAGE_MS.alert, () => node.remove());
  }

  function updateKeyLink() {
    dom.keyLink.href = `${dom.server.value}/#/account/security`;
    dom.keyLink.hidden = !dom.server.value;
  }

  function setLabel(text) {
    dom.btnLink.textContent = text || (linked ? "Replace account" : "Link account");
  }

  function render(account) {
    linked = account.linked;
    dom.panel.removeAttribute("aria-busy");
    dom.status.textContent = linked
      ? `${account.username} on ${account.server.replace("https://", "")}. Your forms go to this account.`
      : "No account linked yet. Submitting to KoboToolbox needs one.";
    dom.btnUnlink.hidden = !linked;
    if (!dom.server.options.length) {
      account.servers.forEach((s) => dom.server.append(el("option", { value: s.url, text: s.name })));
    }
    if (linked) dom.server.value = account.server;
    dom.server.disabled = false;
    dom.btnLink.disabled = false;
    setLabel();
    updateKeyLink();
  }

  async function send(options, progress) {
    showAlert("");
    dom.btnLink.disabled = true;
    dom.btnUnlink.disabled = true;
    if (progress) setLabel(progress);
    try {
      const account = await (await request("/api/kobo-account", options)).json();
      render(account);
      return account;
    } catch (error) {
      showAlert(error.message);
      return null;
    } finally {
      dom.btnLink.disabled = false;
      dom.btnUnlink.disabled = false;
      setLabel();
    }
  }

  dom.server.addEventListener("change", updateKeyLink);

  dom.form.addEventListener("submit", async (event) => {
    event.preventDefault();
    if (dom.btnLink.disabled) return;
    const apiKey = dom.key.value.trim();
    if (!apiKey) {
      showAlert("Paste your API key first.");
      return;
    }
    const account = await send({
      method: "PUT",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ server: dom.server.value, api_key: apiKey }),
    }, "Checking with KoboToolbox…");
    if (account) {
      dom.key.value = "";
      toast("success", "KoboToolbox account linked", `Your forms now go to ${account.username}.`);
    }
  });

  dom.btnUnlink.addEventListener("click", async () => {
    if (!window.confirm("Unlink your KoboToolbox account? Projects already there stay.")) return;
    if (await send({ method: "DELETE" })) toast("success", "KoboToolbox account unlinked");
  });

  request("/api/kobo-account").then((res) => res.json()).then(render).catch((error) => {
    dom.panel.removeAttribute("aria-busy");
    dom.status.textContent = "Couldn't load. Refresh the page to try again.";
    showAlert(error.message);
  });
})();
