(() => {
  const filters = document.getElementById('campaign-filters');
  filters.addEventListener('change', () => filters.requestSubmit());
  document.querySelector('.filter-submit').hidden = true;
  const form = document.getElementById('daily-limit-form');
  if (form) form.addEventListener('submit', async event => {
    event.preventDefault();
    const input = form.elements.daily_send_limit;
    if (!form.reportValidity()) return;
    const value = input.value.trim();
    const feedback = document.getElementById('limit-feedback');
    const button = form.querySelector('button');
    button.disabled = true;
    feedback.textContent = 'Saving…';
    try {
      const response = await fetch(form.dataset.url, {
        method: 'POST', headers: {'Content-Type': 'application/json',
          'X-CSRFToken': form.elements.csrfmiddlewaretoken.value},
        body: JSON.stringify({daily_send_limit: value === '' ? null : Number(value)})
      });
      const data = await response.json();
      if (!response.ok) throw new Error(data.error || 'Could not save the daily limit.');
      location.reload();
    } catch (error) {
      feedback.textContent = error.message || 'Connection failed. Please try again.';
      button.disabled = false;
    }
  });
  const canvas = document.getElementById('campaign-chart');
  if (!canvas) return;
  const draw = () => {
    if (typeof Chart === 'undefined') {
      canvas.parentElement.innerHTML = '<p class="stat-note">Chart unavailable. Expand “View daily data” below to see the results.</p>';
      return;
    }
    const data = JSON.parse(document.getElementById('campaign-chart-data').textContent);
    const series = [
      {label: 'Sent', key: 'sent', color: '#4734f7'},
      {label: 'Received a reply', key: 'replied', color: '#526f24'},
      {label: 'Opens', key: 'opens', color: '#087c9e'},
      {label: 'Clicks', key: 'clicks', color: '#b65313'}
    ];
    const overlapBars = {
      id: 'overlapBars',
      beforeDatasetsDraw(chart) {
        const ctx = chart.ctx;
        data.forEach((day, index) => {
          chart.data.datasets.map((dataset, datasetIndex) => ({
            value: dataset.data[index],
            bar: chart.getDatasetMeta(datasetIndex).data[index],
            visible: chart.isDatasetVisible(datasetIndex)
          })).filter(item => item.visible && item.value > 0)
            .sort((a, b) => b.value - a.value)
            .forEach(item => item.bar.draw(ctx));
        });
        return false;
      }
    };
    new Chart(canvas, {type: 'bar', plugins: [overlapBars], data: {
      labels: data.map(d => d.label), datasets: series.map(series => ({
        label: series.label, data: data.map(d => d[series.key]),
        backgroundColor: series.color, grouped: false,
        borderRadius: 20, borderSkipped: false, maxBarThickness: 28,
        categoryPercentage: .65, barPercentage: 1
      }))
      }, options: {responsive: true, maintainAspectRatio: false,
        animation: matchMedia('(prefers-reduced-motion: reduce)').matches ? false : {duration: 350},
        interaction: {mode: 'index', intersect: false},
        plugins: {legend: {display: false}, tooltip: {callbacks: {
          label: context => {
            const count = context.parsed.y;
            const sent = data[context.dataIndex].sent;
            const rate = sent ? (count / sent * 100).toFixed(1) : '0.0';
            return `${context.dataset.label}: ${count.toLocaleString()}${context.datasetIndex ? ' (' + rate + '% of sends)' : ''}`;
          }
        }}},
        scales: {x: {grid: {display: false}, ticks: {color: '#454545', font: {size: 12, weight: 500}, maxTicksLimit: 10, maxRotation: 0}},
                 y: {beginAtZero: true, grid: {color: '#f0f0f0'}, border: {display: false}, ticks: {color: '#454545', font: {size: 12, weight: 500}, precision: 0}}}
      }});
  };
  if (document.readyState === 'complete') draw(); else window.addEventListener('load', draw, {once: true});
})();
