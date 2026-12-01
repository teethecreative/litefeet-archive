(function () {
  "use strict";
  const open = document.getElementById("lfv-report-open");
  const dialog = document.getElementById("lfv-report-dialog");
  const form = document.getElementById("lfv-report-form");
  const status = document.getElementById("lfv-report-status");
  if (!open || !dialog || !form || !status) return;
  const send = form.querySelector('button[type="submit"]');
  const close = document.getElementById("lfv-report-close");
  const pending = "vault-report-return";
  let busy = false;
  const page = location.pathname;
  function accountEntry() { return document.getElementById("vault-account-entry"); }
  async function show() {
    const account = accountEntry();
    if (account && account.dataset.verified !== "1") {
      try { sessionStorage.setItem(pending, page); } catch (_) {}
      account.click();
      return;
    }
    if (dialog.open) return;
    dialog.showModal();
    form.hidden = false; send.disabled = true;
    status.textContent = "Loading…";
    try {
      const res = await fetch(form.action, {headers:{"X-Vault-Report":"1","Accept":"application/json"},credentials:"same-origin",cache:"no-store"});
      if (!res.ok) throw new Error();
      const data = await res.json();
      if (!data.csrf_token) throw new Error();
      form.elements.csrf_token.value = data.csrf_token;
      form.elements.page.value = page;
      status.textContent = "";
      send.disabled = false;
      form.elements.title.focus();
    } catch (_) { status.textContent = "Couldn't load the report form. Close and try again."; }
  }
  open.addEventListener("click", show);
  close.addEventListener("click", () => { if (!busy) dialog.close(); });
  dialog.addEventListener("cancel", e => { if (busy) e.preventDefault(); });
  dialog.addEventListener("click", e => { if (e.target === dialog && !busy) dialog.close(); });
  form.addEventListener("submit", async e => {
    e.preventDefault();
    if (busy || send.disabled) return;
    busy = true; send.disabled = true; status.textContent = "Sending…";
    try {
      const res = await fetch(form.action, {method:"POST",body:new FormData(form),
        credentials:"same-origin",headers:{"X-Vault-Report":"1","Accept":"application/json"}});
      if (res.ok) {
        const data = await res.json();
        if (!data.ok) throw new Error();
        form.reset(); form.hidden = true;
        status.textContent = "Report submitted. Thank you.";
      } else if (res.status === 429) {
        status.textContent = "Please wait two minutes before sending another report.";
      } else if (res.status === 403 && accountEntry()) {
        status.textContent = "Please sign in before sending your report.";
        dialog.close();
        try { sessionStorage.setItem(pending, page); } catch (_) {}
        accountEntry().click();
      } else { status.textContent = "Couldn't submit your report. Please close and reopen the form, then try again."; }
    } catch (_) { status.textContent = "Couldn't submit your report. Please try again."; }
    finally { busy = false; send.disabled = form.hidden; }
  });
  try {
    const account = accountEntry();
    if (account && account.dataset.verified === "1" && sessionStorage.getItem(pending) === page) {
      sessionStorage.removeItem(pending);
      show();
    }
  } catch (_) {}
})();
