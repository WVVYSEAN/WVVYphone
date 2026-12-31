document.querySelectorAll('[data-company-news]').forEach((panel) => {
  const status = panel.querySelector('[data-news-status]');
  const container = panel.querySelector('[data-news-articles]');
  const more = panel.querySelector('[data-news-more]');
  const load = panel.querySelector('[data-news-load]');
  more.addEventListener('click', () => { container.querySelectorAll('article').forEach(row => row.hidden = false); more.hidden = true; });
  load.addEventListener('click', async () => {
  if (load.disabled) return;
  load.disabled = true;
  load.textContent = 'Loading news…';
  panel.setAttribute('aria-busy', 'true');
  status.textContent = 'Looking for recent coverage…';
  try {
    const response = await fetch(panel.dataset.companyNews, {method: 'POST', credentials: 'same-origin', headers: {'Accept': 'application/json', 'X-CSRFToken': panel.querySelector('[name=csrfmiddlewaretoken]').value}});
    if (!response.ok) throw new Error('Unavailable');
    const data = await response.json();
    const articles = data.articles || [];
    container.replaceChildren();
    more.hidden = true;
    status.textContent = data.error || (articles.length ? 'Recent coverage · updated ' + new Date(data.checked_at).toLocaleDateString() : 'No matching articles found in the last 30 days.');
    articles.forEach((item, index) => {
      const row = document.createElement('article');
      row.style.cssText = 'padding:18px 0;border-top:1px solid #eae2dd';
      row.hidden = index >= 4;
      const link = document.createElement('a');
      const url = new URL(item.url);
      if (!['http:', 'https:'].includes(url.protocol)) return;
      link.href = url.href; link.target = '_blank'; link.rel = 'noopener noreferrer';
      link.textContent = item.title; link.style.cssText = 'font-size:16px;font-weight:600';
      const meta = document.createElement('p'); meta.className = 'cole-meta'; meta.style.marginTop = '8px';
      meta.textContent = item.source + (item.published_date ? ' · ' + new Date(item.published_date + 'T12:00:00').toLocaleDateString() : '') + (item.kind === 'press_release' ? ' · Press release' : ' · News');
      row.append(link, meta); container.append(row);
    });
    more.hidden = articles.length <= 4;
    load.hidden = !data.error;
  } catch (_) { status.textContent = 'News is temporarily unavailable. Please try again later.'; }
  finally {
    load.disabled = false;
    load.textContent = 'Try again';
    panel.removeAttribute('aria-busy');
  }
  });
});
