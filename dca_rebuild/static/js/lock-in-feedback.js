(function () {
  'use strict';
  const panel = document.getElementById('lock-feedback');
  const form = document.getElementById('lock-feedback-form');
  if (!panel || !form) return;
  const status = document.getElementById('lock-feedback-status');
  function show() { panel.hidden = false; panel.scrollIntoView({block:'start'}); panel.focus({preventScroll:true}); }
  document.getElementById('lock-end-test').addEventListener('click', show);
  document.getElementById('lock-feedback-close').addEventListener('click', () => { panel.hidden = true; });
  document.addEventListener('click', event => {
    if (event.target.closest('#lock-score-response')) show();
  });
  const battle = document.getElementById('lock-battle');
  if (battle) new MutationObserver(() => {
    if (battle.querySelector('#lock-restart')) show();
  }).observe(battle, {childList:true,subtree:true});
  form.addEventListener('submit', async event => {
    event.preventDefault();
    const button = form.querySelector('[type=submit]');
    button.disabled = true;
    try {
      const response = await fetch(form.action, {method:'POST',body:new FormData(form)});
      const result = await response.json();
      status.textContent = result.message || result.error || 'Unable to send feedback.';
      if (response.ok) button.hidden = true;
    } catch (_) { status.textContent = 'Unable to send feedback. Please try again.'; }
    finally { button.disabled = false; }
  });
})();
