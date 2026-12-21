(function () {
  "use strict";
  const entry = document.getElementById("vault-account-entry");
  const dialog = document.getElementById("vault-account-dialog");
  const step = document.getElementById("vault-account-step");
  const feedback = document.getElementById("vault-account-feedback");
  if (!entry || !dialog || !step || !feedback) return;
  const paths = new Set(["/account", "/account/login", "/account/setup",
    "/account/reset", "/account/logout", "/awards/dancers-choice/verify-email"]);
  const wasVerified = entry.dataset.verified === "1";
  let verified = wasVerified, busy = false, finished = false;
  let stepURL = new URL("/awards/dancers-choice/verify-email", location.origin);
  const pageReturn = location.pathname + location.search + location.hash;
  function local(value, base) {
    try { const u = new URL(value, base || location.href); return u.origin === location.origin ? u : null; }
    catch (_) { return null; }
  }
  function auth(value, base) {
    const u = local(value, base);
    return u && paths.has(u.pathname) ? u : null;
  }
  function placeEntry() {
    const nav = document.querySelector(".lfv-shell-actions") || document.querySelector(".awards-global-nav");
    if (nav) nav.appendChild(entry);
    else { entry.style.position = "fixed"; entry.style.top = "12px"; entry.style.right = "12px"; entry.style.zIndex = "80"; }
  }
  if (document.readyState === "loading") document.addEventListener("DOMContentLoaded", placeEntry);
  else placeEntry();
  const dismissKey = "vault-login-dismissed-v1";
  let dismissed = false;
  try { dismissed = sessionStorage.getItem(dismissKey) === "1"; } catch (_) {}
  function reveal() {
    const panel = document.getElementById("lfv-menu-panel");
    const top = panel && panel.querySelector(".lfv-menu-top");
    if (top && dialog.parentElement !== panel) top.after(dialog);
    dialog.inert = false;
    if (!dialog.open) dialog.show();
  }
  function show() {
    const panel = document.getElementById("lfv-menu-panel");
    if (panel && panel.hidden) {
      const opener = document.querySelector(".lfv-menu-open");
      if (opener) opener.click();
    }
    reveal();
  }
  function close() {
    if (busy || !dialog.open) return;
    dismissed = true;
    try { sessionStorage.setItem(dismissKey, "1"); } catch (_) {}
    dialog.close();
  }
  function bindMenu() {
    const panel = document.getElementById("lfv-menu-panel");
    if (!panel) return false;
    placeEntry();
    const observer = new MutationObserver(() => {
      if (panel.hidden) {
        if (dialog.open && dialog.parentElement === panel) dialog.close();
      } else if (!wasVerified && !dismissed) reveal();
    });
    observer.observe(panel, {attributes:true, attributeFilter:["hidden"]});
    if (!panel.hidden && !wasVerified && !dismissed) reveal();
    return true;
  }
  function startMenuIntegration() {
    if (bindMenu()) return;
    const observer = new MutationObserver(() => {
      if (bindMenu()) observer.disconnect();
    });
    observer.observe(document.body, {childList:true});
  }
  if (document.readyState === "loading") document.addEventListener("DOMContentLoaded", startMenuIntegration);
  else startMenuIntegration();
  function message(text) { feedback.textContent = text || ""; feedback.hidden = !text; }
  function timezone() {
    try { return Intl.DateTimeFormat().resolvedOptions().timeZone || "UTC"; }
    catch (_) { return "UTC"; }
  }
  function complete(destination) {
    finished = true;
    const u = local(destination);
    // Only navigate to the original public task after authentication completes.
    if (!u || paths.has(u.pathname) ||
        (u.pathname === location.pathname && u.search === location.search)) {
      if (u && u.hash) history.replaceState(null, "", u.href);
      location.reload();
    } else location.assign(u.href);
  }
  function renderStep(main, url) {
    main.querySelectorAll("script,iframe,object,embed").forEach(n => n.remove());
    stepURL = url;
    main.querySelectorAll("form").forEach(form => {
      const target = auth(form.getAttribute("action") || url.href, url.href);
      if (!target) { form.remove(); return; }
      form.action = target.href;
      form.setAttribute("data-vault-auth", "");
      if (target.pathname === "/account/reset") {
        let field = form.querySelector('[name="next"]');
        if (!field) { field = main.ownerDocument.createElement("input"); field.type = "hidden"; field.name = "next"; form.appendChild(field); }
        field.value = pageReturn;
      }
    });
    main.querySelectorAll("a[href]").forEach(link => {
      const target = local(link.getAttribute("href"), url.href);
      if (target) link.href = target.href;
      else link.removeAttribute("href");
    });
    step.replaceChildren(document.importNode(main, true));
    if (url.pathname === "/account/setup" || url.pathname === "/account") verified = true;
    const first = step.querySelector('input:not([type=hidden]):not([type=checkbox])');
    if (first) first.focus();
  }
  async function exchange(url, method, data) {
    if (busy) return;
    let target = auth(url);
    if (!target) { message("Unable to continue. Please try again."); return; }
    busy = true; message(""); dialog.setAttribute("aria-busy", "true");
    const buttons = Array.from(step.querySelectorAll("button"));
    buttons.forEach(b => b.disabled = true);
    try {
      let verb = method || "GET", body = data;
      for (let hops = 0; hops < 8; hops++) {
        const res = await fetch(target.href, {method: verb, body: verb === "GET" ? undefined : body,
          headers: {"X-Vault-Modal": "1"}, credentials: "same-origin", cache: "no-store", redirect: "error"});
        if ((res.headers.get("Content-Type") || "").includes("application/json")) {
          const result = await res.json();
          if (typeof result.verified === "boolean") verified = result.verified;
          if (result.error) { message(result.error); return; }
          if (result.complete) { complete(result.next); return; }
          target = auth(result.next, target.href);
          if (!target) throw new Error("invalid auth step");
          verb = "GET"; body = undefined; continue;
        }
        const doc = new DOMParser().parseFromString(await res.text(), "text/html");
        const main = doc.querySelector("main");
        if ((res.ok || [400,429].includes(res.status)) && main && main.querySelector("form")) renderStep(main, target);
        else if (res.status === 429) message("Please wait before trying again.");
        else if (res.status === 400) message("Check your information or request a new code, then try again.");
        else message("Unable to load this step. Please try again.");
        return;
      }
      message("Unable to continue. Please try again.");
    } catch (_) { message("We couldn't complete this request. Please try again."); }
    finally { busy = false; dialog.removeAttribute("aria-busy"); buttons.forEach(b => b.disabled = false); }
  }
  function openAuth(value) {
    show();
    const u = auth(value);
    if (!u) return;
    if (["/awards/dancers-choice/verify-email","/account/login"].includes(u.pathname) && !u.searchParams.has("next"))
      u.searchParams.set("next", pageReturn);
    exchange(u.href, "GET");
  }
  entry.addEventListener("click", () => wasVerified ? openAuth(entry.dataset.accountUrl) : show());
  dialog.querySelector(".vault-account-close").addEventListener("click", close);
  dialog.addEventListener("click", e => { if (e.target.closest(".vault-account-later")) close(); });
  dialog.addEventListener("cancel", e => { if (busy) e.preventDefault(); });
  dialog.addEventListener("close", () => {
    if (!finished && verified !== wasVerified) location.reload();
  });
  document.addEventListener("keydown", e => { if (e.key === "Escape" && dialog.open && !document.getElementById("lfv-menu-panel")) close(); });
  dialog.addEventListener("submit", e => {
    const form = e.target;
    if (!(form instanceof HTMLFormElement)) return;
    e.preventDefault(); e.stopImmediatePropagation();
    const target = auth(form.getAttribute("action") || stepURL.href, stepURL.href);
    if (!target || busy) return;
    const data = new FormData(form);
    if (e.submitter && e.submitter.name) data.set(e.submitter.name, e.submitter.value);
    if (data.has("timezone")) data.set("timezone", timezone());
    if (data.get("action") === "send" && !data.has("next")) data.set("next", pageReturn);
    exchange(target.href, "POST", data);
  }, true);
  dialog.addEventListener("click", e => {
    const link = e.target.closest("a[href]");
    if (!link) return;
    const destination = local(link.href);
    if (destination && destination.pathname === "/admin/login") { e.stopPropagation(); return; }
    e.preventDefault(); e.stopImmediatePropagation();
    const u = auth(link.href);
    if (u) openAuth(u.href); else close();
  });
  function publicWrite(form) {
    if ((form.method || "").toLowerCase() !== "post" || dialog.contains(form)) return false;
    const u = local(form.action || location.href);
    if (!u) return false;
    const p = u.pathname;
    return !["admin","hosts","account","social","analytics","static"].includes(p.split("/")[1]) &&
      !["/privacy/analytics","/beta/enter","/beta/exit","/awards/dancers-choice/verify-email","/awards/dancers-choice/category-suggestions/check-email"].includes(p);
  }
  document.addEventListener("submit", e => {
    if (!verified && e.target instanceof HTMLFormElement && publicWrite(e.target)) {
      e.preventDefault(); e.stopImmediatePropagation(); show();
    }
  }, true);
  document.addEventListener("click", e => {
    const link = e.target.closest("a[href]");
    if (!link || dialog.contains(link) || e.metaKey || e.ctrlKey || e.shiftKey || e.altKey) return;
    const u = auth(link.href);
    if (u && !["/account/logout","/account/reset"].includes(u.pathname)) {
      e.preventDefault(); openAuth(u.href);
    }
  }, true);
})();
