(function () {
  "use strict";
  const entry = document.getElementById("vault-account-entry");
  if (!entry) return;
  const nav = document.querySelector(".awards-global-nav");
  if (nav) nav.appendChild(entry);
  else { entry.style.position = "fixed"; entry.style.top = "12px"; entry.style.right = "12px"; entry.style.zIndex = "80"; }
  const dialog = document.getElementById("vault-account-dialog");
  if (!dialog) return;
  const storageKey = "vault-onboarding-seen-v1";
  function show() { if (!dialog.open) dialog.showModal(); }
  function close() { dialog.close(); }
  entry.addEventListener("click", show);
  dialog.querySelector(".vault-account-close").addEventListener("click", close);
  dialog.querySelector(".vault-account-later").addEventListener("click", close);
  dialog.addEventListener("click", function (e) { if (e.target === dialog) close(); });
  dialog.addEventListener("close", function () { try { sessionStorage.setItem(storageKey, "1"); } catch (_) {} });
  try { if (!sessionStorage.getItem(storageKey)) { sessionStorage.setItem(storageKey, "1"); show(); } }
  catch (_) { show(); }
  function publicWrite(form) {
    if ((form.method || "").toLowerCase() !== "post" || form.hasAttribute("data-vault-auth")) return false;
    const url = new URL(form.action || location.href, location.href);
    if (url.origin !== location.origin) return false;
    const p = url.pathname;
    return !["admin","hosts","account","social","analytics","static"].includes(p.split("/")[1]) &&
      !["/privacy/analytics","/beta/enter","/beta/exit","/awards/dancers-choice/verify-email","/awards/dancers-choice/category-suggestions/check-email"].includes(p);
  }
  document.addEventListener("submit", function(e) {
    if (e.target instanceof HTMLFormElement && publicWrite(e.target)) {
      e.preventDefault(); e.stopImmediatePropagation(); show();
    }
  }, true);
  document.addEventListener("click", function(e) {
    const link = e.target.closest("a[href]");
    if (!link) return;
    const url = new URL(link.href, location.href);
    if (url.origin === location.origin && url.pathname === "/awards/dancers-choice/verify-email" &&
        !url.searchParams.has("profile")) {
      e.preventDefault(); show();
    }
  }, true);
  dialog.querySelector("form").addEventListener("submit", function () {
    try { dialog.querySelector('[name=timezone]').value = Intl.DateTimeFormat().resolvedOptions().timeZone || "UTC"; } catch (_) {}
  });
})();
