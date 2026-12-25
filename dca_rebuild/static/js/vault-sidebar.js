/* Shared Vault sidebar. Account actions remain separate from navigation. */
(function () {
  'use strict';
  function boot() {
    if (window.__lfvSidebarReady) return;
    const admin = document.querySelector('.ledger-admin-nav');
    const publicNav = document.querySelector('.awards-global-nav');
    const data = document.getElementById('lfv-navigation-data');
    if (!admin && !publicNav) return;
    let items = [];
    if (data) { try { items = JSON.parse(data.textContent); } catch (_) {} }
    if (!admin && (!Array.isArray(items) || !items.length) && !publicNav) return;
    window.__lfvSidebarReady = true;
    const root = document.documentElement;
    root.classList.add('lfv-sidebar-active');
    if (!admin) root.classList.add('lfv-sitewide');
    const sidebar = document.createElement('aside');
    sidebar.id = 'lfv-sidebar';
    sidebar.className = 'lfv-sidebar';
    sidebar.setAttribute('aria-label', admin ? 'Vault admin sidebar' : 'Vault sidebar');
    sidebar.innerHTML = '<div class="lfv-sidebar-brand"><a href="/"><span>THE LITEFEET</span> <strong>VAULT</strong></a><button type="button" class="lfv-sidebar-collapse" aria-label="Collapse sidebar" aria-controls="lfv-sidebar" aria-expanded="true">☰</button></div><div class="lfv-sidebar-links" id="lfv-sidebar-links"></div><div class="lfv-sidebar-tools"><button type="button" class="lfv-sidebar-theme">◐ <span>Theme</span></button></div>';
    const links = sidebar.querySelector('.lfv-sidebar-links');
    const tools = sidebar.querySelector('.lfv-sidebar-tools');
    const collapse = sidebar.querySelector('.lfv-sidebar-collapse');
    const theme = sidebar.querySelector('.lfv-sidebar-theme');
    const mobile = document.createElement('div');
    mobile.className = 'lfv-sidebar-mobilebar';
    mobile.innerHTML = '<button type="button" aria-label="Open navigation" aria-controls="lfv-sidebar" aria-expanded="false">☰</button><a href="/">THE LITEFEET <strong>VAULT</strong></a>';
    const mobileToggle = mobile.querySelector('button');
    const backdrop = document.createElement('div');
    backdrop.className = 'lfv-sidebar-backdrop'; backdrop.hidden = true;
    if (admin) {
      const logout = admin.querySelector('form[action]');
      if (logout) tools.append(logout);
      admin.querySelectorAll('.ledger-admin-nav__links a[href]').forEach(link => {
        const u = new URL(link.href, location.href);
        if (u.pathname === location.pathname && u.search === location.search && (!u.hash || u.hash === location.hash)) {
          link.setAttribute('aria-current', 'page');
          const group = link.closest('details'); if (group) group.open = true;
        }
      });
      links.append(admin);
      if (publicNav) { publicNav.hidden = true; publicNav.style.setProperty('display','none','important'); }
    } else if (Array.isArray(items) && items.length) {
      const nav = document.createElement('nav');
      nav.className = 'lfv-sidebar-public-nav'; nav.setAttribute('aria-label', 'Site navigation');
      function isCurrent(href) {
        try { const u = new URL(href, location.href); return u.pathname === location.pathname && u.search === location.search && (!u.hash || u.hash === location.hash); }
        catch (_) { return false; }
      }
      function link(label, href) {
        const a = document.createElement('a'); a.textContent = label; a.href = href;
        if (isCurrent(href)) a.setAttribute('aria-current', 'page');
        return a;
      }
      items.forEach(item => {
        if (item.children && item.children.length) {
          const details = document.createElement('details');
          const summary = document.createElement('summary'); summary.textContent = item.label;
          if (item.active || isCurrent(item.href) || item.children.some(c => isCurrent(c.href))) {
            details.open = true; summary.dataset.active = 'true';
          }
          details.append(summary);
          if (!['awards','events'].includes(item.key)) details.append(link(item.label + ' overview', item.href));
          item.children.forEach(child => details.append(link(child.label, child.href)));
          nav.append(details);
        } else nav.append(link(item.label, item.href));
      });
      links.append(nav);
      if (publicNav) { publicNav.hidden = true; publicNav.style.setProperty('display', 'none', 'important'); }
    } else if (publicNav) {
      links.append(publicNav);
    }
    // Reuse the newsletter form and its existing submit handler.
    const footerUtilities = document.querySelector('.vault-footer-utilities');
    if (footerUtilities) {
      const utilities = document.createElement('div');
      utilities.className = 'lfv-sidebar-utilities';
      const newsletter = footerUtilities.querySelector('.ledger-footer-newsletter');
      const privacy = footerUtilities.querySelector('.vault-privacy-link');
      const adminLink = footerUtilities.querySelector('.lfv-footer-admin-link');
      if (newsletter) utilities.append(newsletter);
      // Keep privacy controls discoverable without a dedicated sidebar entry.
      if (privacy && !admin && location.pathname.replace(/\/$/, '') === '/about') {
        const main = document.querySelector('main');
        if (main) {
          const privacyNote = document.createElement('p');
          privacyNote.className = 'vault-about-privacy';
          privacy.textContent = 'Privacy preferences';
          privacyNote.append(privacy);
          main.append(privacyNote);
        }
      }
      if (adminLink) utilities.append(adminLink);
      sidebar.append(utilities);
      footerUtilities.remove();
    }
    const access = document.createElement('details');
    access.className = 'lfv-accessibility';
    access.innerHTML = '<summary>Accessibility</summary><label><input type="checkbox" data-pref="text"> Larger text</label><label><input type="checkbox" data-pref="contrast"> Higher contrast</label><label><input type="checkbox" data-pref="motion"> Reduce motion</label>';
    tools.after(access);
    access.querySelectorAll('input').forEach(input => {
      const key = 'lfv-access-' + input.dataset.pref;
      try { input.checked = localStorage.getItem(key) === '1'; } catch (_) {}
      const apply = () => root.classList.toggle(key, input.checked);
      apply();
      input.addEventListener('change', () => {
        apply();
        try { localStorage.setItem(key, input.checked ? '1' : '0'); } catch (_) {}
      });
    });
    document.body.prepend(sidebar, mobile, backdrop);
    document.dispatchEvent(new Event('lfv:sidebar-ready'));
    const media = window.matchMedia('(max-width: 767px)');
    let mobileOpen = false, collapsed = false;
    const inertBefore = new Map();
    function lockBackground(lock) {
      if (lock) {
        Array.from(document.body.children).forEach(node => {
          if (node === sidebar || node === mobile || node === backdrop || node.tagName === 'SCRIPT') return;
          if (!inertBefore.has(node)) inertBefore.set(node, node.inert);
          node.inert = true;
        });
      } else {
        inertBefore.forEach((value, node) => { node.inert = value; });
        inertBefore.clear();
      }
    }
    try { collapsed = localStorage.getItem('lfv-sidebar-collapsed') === '1'; } catch (_) {}
    function sync() {
      root.classList.toggle('lfv-sidebar-collapsed', !media.matches && collapsed);
      root.classList.toggle('lfv-sidebar-open', media.matches && mobileOpen);
      backdrop.hidden = !(media.matches && mobileOpen);
      lockBackground(media.matches && mobileOpen);
      mobileToggle.setAttribute('aria-expanded', String(media.matches && mobileOpen));
      collapse.setAttribute('aria-expanded', String(media.matches ? mobileOpen : !collapsed));
      collapse.setAttribute('aria-label', media.matches ? 'Close navigation' : collapsed ? 'Expand sidebar' : 'Collapse sidebar');
      sidebar.inert = media.matches && !mobileOpen;
      if (media.matches && !mobileOpen) sidebar.setAttribute('aria-hidden', 'true');
      else sidebar.removeAttribute('aria-hidden');
    }
    function closeMobile() {
      if (!mobileOpen) return;
      mobileOpen = false; sync(); mobileToggle.focus();
    }
    collapse.addEventListener('click', () => {
      if (media.matches) closeMobile();
      else {
        collapsed = !collapsed; sync();
        try { localStorage.setItem('lfv-sidebar-collapsed', collapsed ? '1' : '0'); } catch (_) {}
      }
    });
    mobileToggle.addEventListener('click', () => { mobileOpen = true; sync(); collapse.focus(); });
    backdrop.addEventListener('click', closeMobile);
    document.addEventListener('lfv:close-sidebar', closeMobile);
    sidebar.addEventListener('click', e => { if (e.target.closest('a[href]') && media.matches) closeMobile(); });
    document.addEventListener('keydown', e => {
      if (!media.matches || !mobileOpen) return;
      if (e.key === 'Escape') { e.preventDefault(); closeMobile(); }
      if (e.key === 'Tab') {
        const controls = Array.from(sidebar.querySelectorAll('a[href],button,summary,input')).filter(n => n.getClientRects().length && !n.disabled);
        if (!controls.length) return;
        if (e.shiftKey && document.activeElement === controls[0]) { e.preventDefault(); controls[controls.length-1].focus(); }
        else if (!e.shiftKey && document.activeElement === controls[controls.length-1]) { e.preventDefault(); controls[0].focus(); }
      }
    });
    media.addEventListener('change', () => { mobileOpen = false; sync(); });
    function setTheme(next) {
      if (window.LFVTheme) window.LFVTheme.set(next);
      else {
        root.dataset.theme = next; root.classList.toggle('dark', next === 'dark');
        try { localStorage.setItem('litefeet-ledger-theme', next); } catch (_) {}
      }
      theme.setAttribute('aria-label', 'Switch to ' + (next === 'dark' ? 'light' : 'dark') + ' mode');
      theme.setAttribute('aria-pressed', String(next === 'dark'));
    }
    setTheme(root.dataset.theme === 'dark' ? 'dark' : 'light');
    theme.addEventListener('click', () => setTheme(root.dataset.theme === 'dark' ? 'light' : 'dark'));
    root.addEventListener('lfv:themechange', e => {
      const dark = e.detail && e.detail.theme === 'dark';
      theme.setAttribute('aria-pressed', String(dark));
      theme.setAttribute('aria-label', 'Switch to ' + (dark ? 'light' : 'dark') + ' mode');
    });
    sync();
  }
  if (document.readyState === 'loading') document.addEventListener('DOMContentLoaded', boot);
  else boot();
})();

