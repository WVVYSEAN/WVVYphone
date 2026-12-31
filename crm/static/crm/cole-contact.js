(() => {
  const id=document.getElementById('contact-page').dataset.contact;
  const $=id=>document.getElementById(id);
  const request=(path,body)=>coleRequest(`/api/contact/${id}/${path}/`,body);
  async function run(button,error,callback){button.disabled=true;$(error).textContent='';try{await callback();}catch(e){$(error).textContent=e.message;}finally{button.disabled=false;}}
  document.querySelectorAll('[data-stage]').forEach(button=>button.onclick=()=>run(button,'stage-error',async()=>{await request('stage',{stage:button.dataset.stage});location.reload();}));
  let logType='call';
  document.querySelectorAll('[data-log-type]').forEach(button=>button.onclick=()=>{logType=button.dataset.logType;document.querySelectorAll('[data-log-type]').forEach(b=>b.setAttribute('aria-pressed',String(b===button)));});
  const now=new Date();$('log-date').value=new Date(now.getTime()-now.getTimezoneOffset()*60000).toISOString().slice(0,16);
  $('contact-log-form').onsubmit=event=>{event.preventDefault();run(event.submitter,'log-error',async()=>{await request('log/add',{entry_type:logType,occurred_at:new Date($('log-date').value).toISOString(),summary:$('log-summary').value.trim()});location.reload();});};
  $('enroll-form').onsubmit=event=>{event.preventDefault();if(!confirm('Queue this contact for the selected campaign?'))return;run(event.submitter,'enroll-error',async()=>{await request('enroll-campaign',{campaign_id:Number($('campaign-enrollment-select').value),position:$('queue-front').checked?'front':'back'});location.reload();});};
  $('list-form').onsubmit=event=>{event.preventDefault();run(event.submitter,'list-error',async()=>{await coleRequest('/api/contact-lists/add-contacts/',{list_id:Number($('contact-list-select').value),contact_ids:[Number(id)]});location.reload();});};
  $('task-form').onsubmit=event=>{event.preventDefault();run(event.submitter,'task-error',async()=>{await request('tasks',{title:$('task-title').value.trim()});location.reload();});};
  document.querySelectorAll('[data-task]').forEach(box=>box.onchange=()=>run(box,'task-error',async()=>{try{await request('tasks',{id:Number(box.dataset.task),done:box.checked});box.nextElementSibling.style.textDecoration=box.checked?'line-through':'';}catch(e){box.checked=!box.checked;throw e;}}));
  $('sequence-toggle').onclick=event=>run(event.currentTarget,'followup-error',async()=>{await request('toggle-sequence',{});location.reload();});
  $('drip-toggle').onclick=event=>run(event.currentTarget,'followup-error',async()=>{await coleRequest(`/api/drip/${id}/pause/`,{});location.reload();});
  $('copy-email')?.addEventListener('click',async event=>{const button=event.currentTarget;try{await navigator.clipboard.writeText(button.dataset.email);button.textContent='Copied';}catch{button.textContent='Select and copy the email above';}});
  $('compose-open').onclick=()=>$('compose-dialog').showModal();
  $('compose-form').onsubmit=event=>{event.preventDefault();run(event.submitter,'compose-error',async()=>{await coleRequest(`/api/send-email/contact/${id}/`,{subject:$('compose-subject').value.trim(),body:$('compose-body').value.trim()});location.reload();});};
})();
