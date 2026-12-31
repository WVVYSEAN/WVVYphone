(() => {
  let data = JSON.parse(document.getElementById('warming-data').textContent);
  const $ = id => document.getElementById('warming-' + id);
  const text = (id, value) => { $(id).textContent = value; };
  const number = n => Number(n || 0).toLocaleString();
  const date = iso => new Date(iso.slice(0, 10) + 'T12:00:00').toLocaleDateString(undefined, {month:'short', day:'numeric'});
  const percent = n => (Number(n || 0) * 100).toFixed(2) + '%';
  function node(tag, value, className) {
    const el = document.createElement(tag); el.textContent = value;
    if (className) el.className = className;
    return el;
  }
  function renderHealth() {
    const picked = data.campaigns.find(c => String(c.id) === $('campaign').value);
    const m = picked ? picked.metrics : data.metrics;
    text('scope', m ? `${number(m.sends)} sends${data.stage_started_on ? ' since ' + date(data.stage_started_on) : ''}. ${picked ? 'The ramp and daily cap remain shared across all campaigns.' : 'All campaigns contribute to the same domain reputation.'}` : 'Health metrics will appear when the warming plan is running.');
    $('health').replaceChildren();
    [['bounce','Hard bounces','bounced','bounce_rate'], ['complaint','Spam complaints','complained','complaint_rate'], ['unsubscribe','Unsubscribes','unsubscribed','unsubscribe_rate']].forEach(([key,label,count,rate]) => {
      const card = node('div', '', 'warming-gate');
      card.append(node('h3', label), node('strong', m ? (m.judgeable ? percent(m[rate]) : number(m[count])) : '—'));
      const gate = data.gates[key];
      card.append(node('p', m ? `${number(m[count])} of ${number(m.sends)} sends${!m.judgeable ? ' · Building a sample' : ''}` : 'Awaiting warming data'));
      card.append(node('p', `Hold at ${percent(gate.hold)}${gate.back != null ? ' · Step down at ' + percent(gate.back) : ''}`));
      $('health').append(card);
    });
  }
  function render() {
    const d = data;
    text('status', ({ramping:'Ramping',holding:'Needs attention',cruising:'Full volume',paused:'Paused',off:'Not started'})[d.status] || d.status);
    text('sent', number(d.sent_today)); text('cap', number(d.cap));
    text('remaining', number(Math.max(0,d.cap-d.sent_today)) + ' messages left today');
    text('stage', d.enabled ? `${d.stage+1} / ${d.ladder.length}` : '—');
    text('days', d.enabled ? `${Math.min(d.calendar_days ? d.elapsed_days_at_stage : d.sending_days_at_stage,d.days_per_stage)} of ${d.days_per_stage} ${d.calendar_days ? 'calendar' : 'sending'} days at this step` : 'No active ramp');
    text('next', d.enabled ? (d.at_cruise ? 'Full volume' : number(d.ladder[d.stage+1]) + ' / day') : number(d.ladder[d.stage]) + ' / day');
    text('date', d.enabled ? (d.at_cruise ? 'Final stage reached' : d.next_advance_on ? 'Earliest ' + date(d.next_advance_on) : 'On hold until health improves') : 'Starting cap when enabled');
    $('budget').style.width = Math.min(100,d.cap > 0 ? d.sent_today/d.cap*100 : 0) + '%';
    text('explanation', d.enabled ? `Each step needs ${d.days_per_stage} ${d.calendar_days ? 'calendar' : 'sending'} days and healthy sending signals before volume increases. ${d.send_weekends ? 'Weekend sending is included.' : 'Weekend sending is excluded.'}` : 'Start a gradual ramp to build your domain’s sending reputation. Without an active ramp, the daily sending limit in Settings applies.');
    text('note', !d.enabled ? 'The planned ramp is shown below. Starting or resuming opens a fresh health evaluation window at the selected stage.' : d.status === 'holding' ? (d.hold_reason || 'Sending health needs attention.') + ' The ramp will not advance until this clears.' : !d.metrics.judgeable ? `Building a sample: ${number(d.metrics.sends)} sends at this stage. Rate-based decisions need ${number(d.min_sample)} sends; outright failures can still hold the ramp.` : d.verdict === 'advance' ? 'Sending signals are within limits. The ramp is on track for its next step.' : d.verdict_reason);
    $('ladder').replaceChildren();
    d.ladder.forEach((cap,i) => {
      const item = node('li','','' + (d.enabled && i === d.stage ? 'current' : d.enabled && i < d.stage ? 'done' : ''));
      if (d.enabled && i === d.stage) item.setAttribute('aria-current','step');
      item.append(node('small', 'Stage ' + (i+1)), node('strong',number(cap)), node('small', 'emails / day'));
      $('ladder').append(item);
    });
    const selected = $('campaign').value;
    $('campaign').replaceChildren(new Option('All campaigns','all'));
    d.campaigns.forEach(c => $('campaign').add(new Option(`${c.name} · ${number(c.sends)} sends`,c.id)));
    if (d.campaigns.some(c => String(c.id) === selected)) $('campaign').value=selected;
    renderHealth();
    $('events').replaceChildren();
    if (!d.events.length) $('events').append(node('p', d.enabled ? 'No adjustments yet. Decisions will appear as the ramp evaluates sending health.' : 'Start warming to begin tracking ramp decisions.', 'stat-note'));
    d.events.forEach(e => {
      const row = node('article','','warming-event'); const heading=node('div','');
      const when=node('time',date(e.at)); when.dateTime=e.at;
      heading.append(node('strong',({started:'Started',advanced:'Stepped up',held:'Held',stepped_back:'Stepped down',cruise:'Full volume'})[e.kind] || e.kind),when);
      row.append(heading,node('p',e.detail)); $('events').append(row);
    });
    if ($('toggle')) { text('toggle',d.enabled ? 'Pause warming' : d.status === 'paused' ? 'Resume warming' : 'Start warming'); $('toggle').disabled=false; }
  }
  $('campaign').addEventListener('change',renderHealth);
  if ($('toggle')) $('toggle').addEventListener('click',async () => {
    if (!confirm(data.enabled ? 'Pause the warming ramp? The daily sending limit in Settings will apply instead.' : 'Start the warming ramp at ' + number(data.ladder[data.stage]) + ' emails per day? This opens a fresh evaluation window.')) return;
    $('toggle').disabled=true; $('error').hidden=true;
    try {
      const csrf = document.cookie.split('; ').find(c => c.startsWith('csrftoken='));
      const response = await fetch('/api/warming/update/',{method:'POST',headers:{'Content-Type':'application/json','X-CSRFToken':csrf ? decodeURIComponent(csrf.split('=')[1]) : ''},body:JSON.stringify({action:data.enabled ? 'disable' : 'enable'})});
      const result=await response.json(); if (!response.ok || result.error) throw new Error(result.error || 'Unable to update warming.');
      data=result; render();
    } catch (err) { text('error',err.message); $('error').hidden=false; $('toggle').disabled=false; }
  });
  render();
})();
