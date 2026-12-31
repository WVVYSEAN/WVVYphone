(() => {
  'use strict';
  const pane = document.getElementById('assistant-pane');
  if (!pane) return;
  const $ = id => document.getElementById(id);
  const scope = `wvvy-assistant:${pane.dataset.workspace}:${pane.dataset.user}`;
  const messages = $('assistant-messages');
  const welcome = messages.firstElementChild.cloneNode(true);
  let thread = '', activeRun = null, attachment = null, lastRender = '', polling = false, sending = false;
  const csrf = pane.querySelector('[name=csrfmiddlewaretoken]').value;
  const readLocal = key => { try { return localStorage.getItem(key); } catch { return null; } };
  const saveLocal = (key, value) => { try { localStorage.setItem(key, value); } catch {} };
  const node = (tag, text, cls) => { const el = document.createElement(tag); if (text !== undefined) el.textContent = text; if (cls) el.className = cls; return el; };
  function error(text = '') { $('assistant-error').hidden = !text; $('assistant-error').textContent = text; }
  async function api(path, data, form) {
    const response = await fetch(`/api/assistant/${path}`, {method: data || form ? 'POST' : 'GET', credentials: 'same-origin',
      headers: data || form ? {'X-CSRFToken': csrf, ...(form ? {} : {'Content-Type':'application/json'})} : {}, body: form || (data ? JSON.stringify(data) : undefined)});
    if (response.redirected || !response.headers.get('content-type')?.includes('application/json')) throw new Error('Your session has expired. Refresh the page to sign in.');
    const result = await response.json();
    if (!response.ok) throw new Error(result.error || 'This request could not be completed.');
    return result;
  }
  function button(text, handler, cls) { const b = node('button', text, cls); b.type = 'button'; b.addEventListener('click', async () => { b.disabled = true; error(); try { await handler(); } catch (e) { error(e.message); } finally { b.disabled = false; } }); return b; }
  function richText(text) {
    const el = node('div', undefined, 'assistant-message assistant-reply');
    const pattern = /\[([^\]]+)\]\((\/[^\s)]*)\)|\*\*([^*]+)\*\*/g; let at = 0, match;
    while ((match = pattern.exec(text))) { el.append(document.createTextNode(text.slice(at, match.index))); if (match[3]) el.append(node('strong',match[3])); else if (!match[2].startsWith('//') && !match[2].includes('\\')) { const a = node('a',match[1]); a.href = match[2]; el.append(a); } else el.append(document.createTextNode(match[0])); at = pattern.lastIndex; }
    el.append(document.createTextNode(text.slice(at))); return el;
  }
  function details(label, data) { const d = node('details'); d.append(node('summary', label), node('pre', JSON.stringify(data,null,2))); return d; }
  function render(runs) {
    const stamp = JSON.stringify(runs); if (stamp === lastRender) return;
    const nearBottom = messages.scrollHeight - messages.scrollTop - messages.clientHeight < 100;
    lastRender = stamp; messages.replaceChildren(); activeRun = null;
    if (!runs.length) messages.append(welcome.cloneNode(true));
    for (const run of runs) {
      messages.append(node('div',run.prompt,'assistant-message assistant-user'));
      if (run.attachment) messages.append(node('div',`Attached: ${run.attachment}`,'assistant-status'));
      for (const action of run.actions) {
        const card = node('div',undefined,'assistant-action');
        card.append(node('h3',action.name.replaceAll('_',' ')), node('div',action.status.replaceAll('_',' '),'assistant-status'));
        if (action.preview.effect) card.append(node('p',action.preview.effect));
        if (action.preview.arguments) {
          const args = action.preview.arguments;
          for (const key of ['name','count','frequency','timezone','starts_at','subject','subject_line','status','enabled','email']) if (Object.hasOwn(args,key)) card.append(node('p',`${key.replaceAll('_',' ')}: ${args[key]}`));
          if (args.body) card.append(node('pre',args.body));
          const records = action.preview.records || [];
          if (records.length) card.append(node('p',`Affected records: ${records.length}. ${records.slice(0,5).map(r=>r.name||r.company_name||r.subject||`#${r.id}`).join(', ')}${records.length>5?'…':''}`));
          card.append(details('Review exact action and records',action.preview));
        }
        if (action.status === 'pending' && run.status === 'awaiting_approval') {
          const row = node('div',undefined,'assistant-row');
          row.append(button('Approve & run',async()=>{try {await api(`actions/${action.id}/`,{decision:'approve'});} finally {await refresh();}},'assistant-approve'),button('Decline',async()=>{await api(`actions/${action.id}/`,{decision:'reject'});await refresh();}));card.append(row);
        }
        if (Object.keys(action.result).length) card.append(details('Result',action.result));
        if (action.can_undo) card.append(button('Undo edit',async()=>{await api(`actions/${action.id}/undo/`,{});await refresh();}));
        messages.append(card);
      }
      if (run.answer) messages.append(richText(run.answer));
      if (['queued','running','awaiting_approval'].includes(run.status)) { activeRun = run.id; messages.append(node('div',run.status === 'queued' ? 'Queued — work continues even if you leave this page.' : run.status === 'running' ? 'Working…' : 'Waiting for your review.','assistant-status')); }
    }
    $('assistant-send').disabled = !!activeRun; $('assistant-stop').hidden = !activeRun;
    if (nearBottom || runs.length===1) messages.scrollTop = messages.scrollHeight;
  }
  async function refresh() { if (!thread || polling) return; polling = true; try { const result = await api(`threads/${thread}/`); render(result.runs); } finally { polling = false; } }
  async function loadThreads(selected) {
    const result = await api('threads/');
    if (!result.threads.length) { const created = await api('threads/',{}); return loadThreads(created.id); }
    $('assistant-thread').replaceChildren(...result.threads.map(t=>{const o=node('option',t.title);o.value=t.id;return o;}));
    const preferred = selected || new URLSearchParams(location.search).get('assistant_thread') || readLocal(scope+':thread');
    thread = result.threads.some(t=>t.id===preferred) ? preferred : result.threads[0].id;
    $('assistant-thread').value = thread; saveLocal(scope+':thread',thread); lastRender=''; await refresh();
  }
  $('assistant-thread').addEventListener('change',async e=>{thread=e.target.value;saveLocal(scope+':thread',thread);lastRender='';try{await refresh();}catch(e){error(e.message);}});
  $('assistant-new').addEventListener('click',async()=>{try{const t=await api('threads/',{});await loadThreads(t.id);}catch(e){error(e.message);}});
  $('assistant-compose').addEventListener('submit',async e=>{e.preventDefault();const input=$('assistant-input');if(!input.value.trim()||activeRun||sending||!thread)return;error();sending=true;$('assistant-send').disabled=true;
    const selected = [...document.querySelectorAll('.contact-select:checked')].map(x=>Number(x.value)).filter(x=>Number.isInteger(x)&&x>0).slice(0,100);
    const signature=JSON.stringify([thread,input.value,selected,attachment]);
    let pending;try{pending=JSON.parse(readLocal(scope+':pending')||'null');}catch{}
    if(!pending||pending.signature!==signature)pending={signature,key:crypto.randomUUID()};
    saveLocal(scope+':pending',JSON.stringify(pending));
    try {await api(`threads/${thread}/`,{message:input.value,request_key:pending.key,page:(location.pathname+location.search).slice(0,250),selected_contacts:selected,attachment_id:attachment?.id||null,attachment_name:attachment?.name||'',attachment_text:attachment?.text||''});saveLocal(scope+':pending','');input.value='';saveLocal(scope+':draft','');attachment=null;$('assistant-attachment').hidden=true;await refresh();}
    catch(e){error(e.message);$('assistant-send').disabled=false;}finally{sending=false;}});
  $('assistant-input').value=readLocal(scope+':draft')||'';
  $('assistant-input').addEventListener('input',e=>saveLocal(scope+':draft',e.target.value));
  $('assistant-input').addEventListener('keydown',e=>{if(e.key==='Enter'&&!e.shiftKey&&!e.isComposing){e.preventDefault();$('assistant-compose').requestSubmit();}});
  messages.addEventListener('click',e=>{const b=e.target.closest('[data-prompt]');if(b){$('assistant-input').value=b.dataset.prompt;$('assistant-input').focus();}});
  $('assistant-stop').addEventListener('click',async()=>{try{if(activeRun)await api(`runs/${activeRun}/stop/`,{});await refresh();}catch(e){error(e.message);}});
  $('assistant-file').addEventListener('change',async e=>{const f=e.target.files[0];if(!f)return;const form=new FormData();form.append('file',f);try{attachment=await api('upload/',null,form);const box=$('assistant-attachment');box.replaceChildren(document.createTextNode(attachment.name+' '),button('Remove',()=>{attachment=null;box.hidden=true;}));box.hidden=false;}catch(e){error(e.message);}e.target.value='';});
  async function loadMemory(){const data=await api('memories/');$('assistant-authority-label').hidden=!data.admin;const list=$('assistant-memory-list');list.replaceChildren();for(const m of data.memories){const card=node('article',undefined,'assistant-memory-card');card.append(node('strong',m.key),node('p',m.content),node('small',`${m.scope}${m.authoritative?' · authoritative':''} · revision ${m.revision}`),node('p',m.source,'assistant-muted'));const row=node('div',undefined,'assistant-row');row.append(button('Edit',()=>{const f=$('assistant-memory-form');for(const key of ['id','revision','key','content','scope'])f.elements[key].value=m[key];f.elements.authoritative.checked=m.authoritative;f.scrollIntoView({block:'nearest'});}),button('Forget',async()=>{if(!confirm(`Forget “${m.key}”?`))return;await api('memories/',{operation:'delete',id:m.id});await loadMemory();}));if(!m.authoritative||data.admin)card.append(row);list.append(card);}}
  $('assistant-memory-form').addEventListener('submit',async e=>{e.preventDefault();const f=e.target;const data={key:f.elements.key.value,content:f.elements.content.value,scope:f.elements.scope.value,authoritative:f.elements.authoritative.checked};if(f.elements.id.value){data.id=Number(f.elements.id.value);data.revision=Number(f.elements.revision.value);}try{await api('memories/',data);f.reset();f.elements.id.value='';f.elements.revision.value='';await loadMemory();}catch(e){error(e.message);}});
  $('assistant-memory-reset').addEventListener('click',()=>{$('assistant-memory-form').reset();$('assistant-memory-form').elements.id.value='';$('assistant-memory-form').elements.revision.value='';});
  async function loadUpdates(){const data=await api('notifications/');const f=$('assistant-preferences');f.elements.email.checked=data.preferences.email;f.elements.proactive.checked=data.preferences.proactive;f.elements.draft_suggestions.checked=data.preferences.draft_suggestions;f.elements.email_frequency.value=data.preferences.email_frequency;const list=$('assistant-notification-list');list.replaceChildren();$('assistant-unread').textContent=data.notifications.filter(n=>!n.read).length||'';for(const n of data.notifications){const card=node('article',undefined,'assistant-notification');card.append(node('p',n.text));const a=node('a','Open in app ↗');a.href=n.link;card.append(a);if(!n.read)card.append(button('Mark read',async()=>{await api('notifications/',{read_id:n.id});await loadUpdates();}));list.append(card);}if(!data.notifications.length)list.append(node('p','No updates right now.','assistant-muted'));}
  $('assistant-preferences').addEventListener('submit',async e=>{e.preventDefault();const f=e.target;try{await api('notifications/',{email:f.elements.email.checked,proactive:f.elements.proactive.checked,draft_suggestions:f.elements.draft_suggestions.checked,email_frequency:f.elements.email_frequency.value});error();}catch(e){error(e.message);}});
  pane.querySelectorAll('[data-section]').forEach(b=>b.addEventListener('click',async()=>{error();pane.querySelectorAll('[data-section]').forEach(x=>{x.setAttribute('aria-pressed',String(x===b));$('assistant-'+x.dataset.section).hidden=x!==b;});try{if(b.dataset.section==='memory')await loadMemory();if(b.dataset.section==='updates')await loadUpdates();}catch(e){error(e.message);}}));
  function open(value){document.body.classList.toggle('assistant-is-open',value);$('assistant-backdrop').hidden=!value;$('assistant-open').setAttribute('aria-expanded',String(value));if(value){pane.setAttribute('role','dialog');pane.setAttribute('aria-modal','true');$('assistant-input').focus();}else{pane.removeAttribute('role');pane.removeAttribute('aria-modal');$('assistant-open').focus();}}
  $('assistant-open').addEventListener('click',()=>open(true));$('assistant-close').addEventListener('click',()=>open(false));$('assistant-backdrop').addEventListener('click',()=>open(false));
  pane.addEventListener('keydown',e=>{if(!matchMedia('(max-width:1050px)').matches)return;if(e.key==='Escape')open(false);if(e.key==='Tab'&&document.body.classList.contains('assistant-is-open')){const focusable=[...pane.querySelectorAll('button,input,textarea,select,a,[tabindex="0"]')].filter(x=>!x.disabled&&x.getClientRects().length);const first=focusable[0],last=focusable[focusable.length-1];if(e.shiftKey&&document.activeElement===first){e.preventDefault();last.focus();}else if(!e.shiftKey&&document.activeElement===last){e.preventDefault();first.focus();}}});
  matchMedia('(max-width:1050px)').addEventListener('change',e=>{if(!e.matches)open(false);});
  const resizer=$('assistant-resizer');
  function width(value){const n=Math.max(300,Math.min(540,Number(value)||350));document.documentElement.style.setProperty('--assistant-width',n+'px');resizer.setAttribute('aria-valuenow',String(n));saveLocal(scope+':width',String(n));}
  width(readLocal(scope+':width'));
  resizer.addEventListener('pointerdown',e=>{resizer.setPointerCapture(e.pointerId);});
  resizer.addEventListener('pointermove',e=>{if(resizer.hasPointerCapture(e.pointerId))width(e.clientX);});
  resizer.addEventListener('keydown',e=>{if(['ArrowLeft','ArrowRight'].includes(e.key)){e.preventDefault();width(Number(resizer.getAttribute('aria-valuenow'))+(e.key==='ArrowRight'?20:-20));}});
  loadThreads().catch(e=>error(e.message));loadUpdates().catch(()=>{});
  setInterval(()=>{if(!document.hidden)refresh().catch(e=>error(e.message));},2500);
  setInterval(()=>{if(!document.hidden)loadUpdates().catch(()=>{});},60000);
})();
