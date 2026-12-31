(() => {
  const form = document.getElementById('schedule-form');
  if (!form) return;
  const byId = id => document.getElementById(id);
  const panel = byId('schedule-list-panel');
  const feedback = byId('schedule-feedback');
  const text = (tag, value, className) => {
    const node = document.createElement(tag);
    node.textContent = value;
    if (className) node.className = className;
    return node;
  };
  let saving = false;
  let loading = false;
  byId('schedule-zone').value = Intl.DateTimeFormat().resolvedOptions().timeZone || 'America/Chicago';
  const start = new Date(Date.now() + 3600000);
  start.setMinutes(start.getMinutes() - start.getTimezoneOffset());
  byId('schedule-start').value = start.toISOString().slice(0, 16);
  byId('schedule-type').addEventListener('change', () => {
    byId('schedule-frequency-wrap').hidden = byId('schedule-type').value !== 'recurring';
  });
  const formatNext = schedule => schedule.next_run_at
    ? new Intl.DateTimeFormat(undefined, {dateStyle:'medium', timeStyle:'short', timeZone:schedule.timezone}).format(new Date(schedule.next_run_at)) + ` (${schedule.timezone})`
    : 'No future run';

  function render(rows) {
    panel.replaceChildren();
    if (!rows.length) panel.append(text('p', 'No scheduled searches yet.', 'cole-muted'));
    for (const schedule of rows) {
      const card = document.createElement('article');
      card.style.cssText = 'border:1px solid #ddd;border-radius:12px;padding:14px;overflow-wrap:anywhere';
      card.append(text('h3', schedule.name), text('p', `${schedule.frequency} · ${schedule.count} contacts · ${schedule.enabled ? 'On' : 'Off'}`, 'cole-meta'));
      card.append(text('p', `Next: ${formatNext(schedule)}`, 'cole-meta'));
      if (schedule.last_result) card.append(text('p', schedule.last_result, 'cole-muted'));
      const controls = document.createElement('div');
      controls.className = 'cole-row';
      controls.style.flexWrap = 'wrap';
      for (const [label, action] of [[schedule.enabled ? 'Turn off' : 'Turn on', 'toggle'], ['Delete', 'delete']]) {
        const button = text('button', label, 'cole-outline');
        button.type = 'button';
        button.setAttribute('aria-label', `${label} ${schedule.name}`);
        button.addEventListener('click', async () => {
          if (action === 'delete' && !confirm(`Delete scheduled search “${schedule.name}”?`)) return;
          button.disabled = true;
          try {
            const data = await postJson(`/api/prospeo/schedules/${schedule.id}/${action}/`, {enabled: !schedule.enabled});
            if (data.error) throw new Error(data.error);
            render(data.schedules);
            feedback.textContent = action === 'delete' ? 'Schedule deleted.' : 'Schedule updated.';
          } catch (error) { feedback.textContent = error.message; button.disabled = false; }
        });
        controls.append(button);
      }
      card.append(controls);
      panel.append(card);
    }
  }

  async function refresh() {
    if (loading) return;
    loading = true;
    try {
      const response = await fetch('/api/prospeo/schedules/');
      const data = await response.json();
      if (!response.ok || data.error) throw new Error(data.error || 'Could not load schedules.');
      render(data.schedules);
    } catch (error) { panel.textContent = error.message; }
    finally { loading = false; }
  }
  form.addEventListener('submit', async event => {
    event.preventDefault();
    if (saving) return;
    saving = true;
    byId('schedule-save').disabled = true;
    feedback.textContent = 'Saving schedule…';
    try {
      const data = await postJson('/api/prospeo/schedules/', {
        name: byId('schedule-name').value, filters: buildFilters(),
        frequency: byId('schedule-type').value === 'once' ? 'once' : byId('schedule-frequency').value,
        starts_at: byId('schedule-start').value, timezone: byId('schedule-zone').value,
        count: byId('schedule-count').value, campaign_id: byId('schedule-campaign').value || null,
        list_id: byId('schedule-list').value || null,
      });
      if (data.error) throw new Error(data.error);
      render(data.schedules);
      feedback.textContent = 'Scheduled search saved. Manage it in the panel on the right.';
    } catch (error) { feedback.textContent = error.message; }
    finally { saving = false; byId('schedule-save').disabled = false; }
  });
  byId('schedule-refresh').addEventListener('click', refresh);
  refresh();
  setInterval(() => { if (!document.hidden && !saving) refresh(); }, 30000);
})();
