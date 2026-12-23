(() => {
  const page=document.getElementById('dca-ballot');
  const form=document.getElementById('final-ballot');
  function refreshChoices() {
    if (!form) return;
    form.querySelectorAll('.lf-ballot-writein').forEach(row => {
      const radio=row.querySelector('input[type=radio]'), field=row.querySelector('.lf-ballot-writein-field');
      if (field) { field.hidden=!radio.checked; const input=field.querySelector('input'); if (input) input.disabled=!radio.checked; }
    });
    const n=form.querySelectorAll('input[type=radio]:checked').length;
    const meter=form.querySelector('#ballot-meter'), progress=form.querySelector('#ballot-progress');
    if (meter && progress) { meter.value=n; progress.textContent=n+' of '+meter.max+' categories selected'; }
  }
  if (form) {
    form.addEventListener('change',refreshChoices);
    form.addEventListener('input',e => {
      if (!e.target.matches('.lf-ballot-writein input[type=text]')) return;
      const radio=e.target.closest('.lf-ballot-writein').querySelector('input[type=radio]');
      if (radio && e.target.value.trim()) { radio.checked=true; refreshChoices(); }
    });
    form.addEventListener('click',e => {
      const button=e.target.closest('[data-category]');
      if (!button) return;
      form.querySelectorAll('input[name="vote_'+button.dataset.category+'"]').forEach(i => i.checked=false);
      refreshChoices();
    });
    form.addEventListener('submit',e => {
      const feedback=form.querySelector('#ballot-feedback');
      const n=form.querySelectorAll('input[type=radio]:checked').length;
      for (const radio of form.querySelectorAll('input[value=writein]:checked')) {
        const field=radio.closest('.lf-ballot-writein').querySelector('input[type=text]');
        if (!field || !field.value.trim()) {
          e.preventDefault(); if (feedback) feedback.textContent='Enter a name for each selected write-in.';
          if (field) field.focus(); return;
        }
      }
      if (!n) { e.preventDefault(); if (feedback) feedback.textContent='Choose at least one nominee before submitting.'; return; }
      if (!confirm('Submit '+n+' selection'+(n===1?'':'s')+'? Your ballot cannot be changed and your next ballot opens in 24 hours.')) e.preventDefault();
    });
    refreshChoices();
  }
  const countdown=document.getElementById('remaining');
  if (countdown) {
    const deadline=Date.now()+Number(countdown.dataset.seconds)*1000;
    const tick=() => {
      const s=Math.max(0,Math.ceil((deadline-Date.now())/1000));
      countdown.textContent=Math.floor(s/3600)+'h '+Math.floor(s%3600/60)+'m '+s%60+'s';
      if (!s) location.reload();
    };
    tick(); setInterval(tick,1000);
  }
  if (!page || !form || !Number(page.dataset.standingsRefreshSeconds)) return;
  let deadline=Date.now()+Number(page.dataset.standingsRefreshSeconds)*1000, loading=false, timer;
  function schedule(seconds) {
    clearTimeout(timer);
    deadline=Date.now()+seconds*1000;
    timer=setTimeout(update,Math.max(1000,seconds*1000));
  }
  async function update() {
    if (loading) return;
    if (Date.now()<deadline) { timer=setTimeout(update,deadline-Date.now()); return; }
    loading=true;
    try {
      const response=await fetch(location.href,{credentials:'same-origin',cache:'no-store'});
      if (!response.ok) throw new Error('Standings unavailable');
      const doc=new DOMParser().parseFromString(await response.text(),'text/html');
      const nextPage=doc.getElementById('dca-ballot'), nextForm=doc.getElementById('final-ballot');
      if (!nextPage || !nextForm || nextPage.dataset.standingsState!==page.dataset.standingsState) {
        location.reload(); return;
      }
      const selected=new Map(Array.from(form.querySelectorAll('input[type=radio]:checked')).map(r=>[r.name,r.value]));
      const entries=new Map(Array.from(form.querySelectorAll('.lf-ballot-writein-field input')).map(i=>[i.name,i.value]));
      form.innerHTML=nextForm.innerHTML;
      form.querySelectorAll('input[type=radio]').forEach(r=>{ if (!r.disabled && selected.get(r.name)===r.value) r.checked=true; });
      form.querySelectorAll('.lf-ballot-writein-field input').forEach(i=>{ if (entries.has(i.name)) i.value=entries.get(i.name); });
      refreshChoices();
      const seconds=Number(nextPage.dataset.standingsRefreshSeconds);
      if (seconds>0) schedule(seconds);
    } catch (_) { schedule(60); }
    finally { loading=false; }
  }
  schedule(Number(page.dataset.standingsRefreshSeconds));
  document.addEventListener('visibilitychange',()=>{ if (!document.hidden && Date.now()>=deadline) update(); });
})();
