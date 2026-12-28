(() => {
  document.addEventListener('pd:before-update', () => {
    document.querySelectorAll('[data-contributions-chart]').forEach(canvas => window.Chart?.getChart(canvas)?.destroy());
  });
  const init = () => {
  'use strict';

  const root = document.querySelector('[data-contributions-workspace]');
  const dataElement = document.getElementById('contributions-chart-data');
  if (!root || !dataElement || root.dataset.bound) return;
  root.dataset.bound = "true";

  const data = JSON.parse(dataElement.textContent);
  const tabs = [...root.querySelectorAll('[data-summary-tab]')];
  const panels = [...root.querySelectorAll('[data-summary-panel]')];
  const canvas = root.querySelector('[data-contributions-chart]');
  const empty = root.querySelector('[data-chart-empty]');
  const title = root.querySelector('[data-chart-title]');
  const description = root.querySelector('[data-chart-description]');
  const currency = new Intl.NumberFormat('es-MX', { style: 'currency', currency: 'MXN' });
  const reducedMotion = window.matchMedia('(prefers-reduced-motion: reduce)').matches;
  let chart = null;
  let currentConcept = 0;

  const copy = {
    conceptos: ['Comparación por concepto', 'Hasta ocho conceptos con mayor importe registrado en la consulta.'],
    manzanas: ['Comparación por manzana', 'Hasta ocho territorios en el orden del resumen.'],
    ciudadanos: ['Aportaciones por ciudadano', 'Hasta ocho ciudadanos en el orden de la página actual.'],
  };
  const remember = (name, value) => {
    const url = new URL(window.location.href);
    url.searchParams.set(name, value);
    history.replaceState({}, '', url);
    document.querySelectorAll(`input[name="${name}"]`).forEach(input => { input.value = value; });
  };
  const clearChart = () => {
    if (chart) chart.destroy();
    chart = null;
  };
  const showEmpty = message => {
    clearChart();
    canvas.hidden = true;
    empty.hidden = false;
    empty.textContent = message;
  };
  const moneyTooltip = context => `${context.dataset.label || context.label}: ${currency.format(context.raw)}`;
  const commonOptions = {
    responsive: true,
    maintainAspectRatio: false,
    animation: reducedMotion ? false : { duration: 250 },
    plugins: { tooltip: { callbacks: { label: moneyTooltip } } },
  };

  const render = name => {
    [title.textContent, description.textContent] = copy[name];
    if (!window.Chart) {
      showEmpty('No fue posible inicializar la gráfica. Los datos permanecen disponibles en el resumen.');
      return;
    }
    clearChart();
    canvas.hidden = false;
    empty.hidden = true;
    const rows = data[name].filter(row => row.total > 0);
    if (!rows.length) return showEmpty('No hay importes positivos para graficar en esta consulta.');
    const config = {
      type: 'bar',
      data: {
        labels: rows.map(row => row.nombre),
        datasets: [{ label: 'Abonos registrados', data: rows.map(row => row.total), backgroundColor: '#247567', borderRadius: 6 }],
      },
      options: {
        ...commonOptions, indexAxis: 'y',
        plugins: { ...commonOptions.plugins, legend: { display: false } },
        scales: {
          x: { beginAtZero: true, grid: { color: '#e2e8f0' }, ticks: { maxTicksLimit: 4, callback: value => currency.format(value) } },
          y: { grid: { display: false }, ticks: { autoSkip: false, callback(value) {
            const label = this.getLabelForValue(value);
            return label.length > 24 ? label.slice(0, 23) + '…' : label;
          } } },
        },
      },
    };
    canvas.setAttribute('aria-label', copy[name][0] + '. Consulta los importes exactos en el desglose.');
    chart = new window.Chart(canvas, config);
  };

  const selectSummary = (name, focus = false) => {
    tabs.forEach(tab => { const active = tab.dataset.summaryTab === name; tab.setAttribute('aria-selected', String(active)); tab.tabIndex = active ? 0 : -1; if (focus && active) tab.focus(); });
    panels.forEach(panel => { panel.hidden = panel.dataset.summaryPanel !== name; });
    remember('resumen', name);
    render(name);
  };
  tabs.forEach((tab, index) => {
    tab.addEventListener('click', event => {
      if (event.ctrlKey || event.metaKey || event.shiftKey || event.altKey) return;
      event.preventDefault();
      selectSummary(tab.dataset.summaryTab);
    });
    tab.addEventListener('keydown', event => {
      if (!['ArrowLeft', 'ArrowRight', 'Home', 'End'].includes(event.key)) return;
      event.preventDefault();
      const next = event.key === 'Home' ? 0 : event.key === 'End' ? tabs.length - 1 : (index + (event.key === 'ArrowRight' ? 1 : -1) + tabs.length) % tabs.length;
      selectSummary(tabs[next].dataset.summaryTab, true);
    });
  });

  const carousel = root.querySelector('[data-concept-carousel]');
  if (carousel) {
    const slides = [...carousel.querySelectorAll('[data-concept-slide]')];
    const previous = carousel.querySelector('[data-concept-previous]');
    const next = carousel.querySelector('[data-concept-next]');
    const status = carousel.querySelector('[data-concept-status]');
    currentConcept = Math.max(0, slides.findIndex(slide => !slide.hidden));
    const show = index => {
      currentConcept = Math.min(Math.max(index, 0), slides.length - 1);
      slides.forEach((slide, position) => { slide.hidden = position !== currentConcept; });
      previous.disabled = currentConcept === 0;
      next.disabled = currentConcept === slides.length - 1;
      status.textContent = `Concepto ${currentConcept + 1} de ${slides.length}`;
      remember('concepto_indice', currentConcept + 1);
    };
    previous.addEventListener('click', () => show(currentConcept - 1));
    next.addEventListener('click', () => show(currentConcept + 1));
    show(currentConcept);
  }
  const active = tabs.find(tab => tab.getAttribute('aria-selected') === 'true') || tabs[0];
  selectSummary(active.dataset.summaryTab);
};
  init();
  document.addEventListener("pd:updated", init);
})();
