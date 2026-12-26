/* Job Radar charts (Chart.js 4), shared by the market, usage and sources pages: one look for every chart.
   Colours come from app.css's design tokens (re-read on a theme switch); marks are thin, the value sits at the tip of
   each bar, the tooltip names every part, and each chart card has a table view (its chart ⇄ table buttons).

   A page draws its charts with JRCharts.draw(C => { C.barChart("id", rows); … }): the function runs once the web font
   is ready (axis labels are measured with it) and again on every theme switch.
   Rows are [label, value, …]; stacked charts take {series: [{label, color}], rows: [[label, [value per series]]]};
   a colour is a CSS variable's name ("series-1", "ramp-2", "chart-context"). */
(() => {
  const MONTHS = ["Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec"];
  const day = iso => { const [, m, d] = iso.split("-"); return `${+d} ${MONTHS[+m - 1]}`; };
  const short = s => { const t = String(s); return t.length > 26 ? t.slice(0, 25) + "…" : t; };
  const nice = s => short(String(s).replace(/_/g, " ").replace(/\s+d\.o\.o\.?/i, "")
                                   .replace(/^./, c => c.toUpperCase()));
  const fmt = n => Math.round(n).toLocaleString("en");
  const charts = [];

  function tokens() {
    const css = getComputedStyle(document.documentElement), v = k => css.getPropertyValue(k).trim();
    return { series: v("--series-1"), text: v("--text"), text2: v("--text-2"), muted: v("--muted"),
             grid: v("--chart-grid"), axis: v("--chart-axis"), surface: v("--surface"), border: v("--border-strong"),
             font: v("--font"), paint: key => v(`--${key}`) };  // paint("ramp-1"): a colour named by the server
  }
  function wash(hex, a) {  // the series hue as a translucent fill
    const n = parseInt(hex.slice(1), 16);
    return `rgba(${n >> 16 & 255}, ${n >> 8 & 255}, ${n & 255}, ${a})`;
  }

  // a vertical hairline at the hovered day (line charts)
  const crosshair = {
    id: "crosshair",
    afterDatasetsDraw(chart) {
      const a = chart.tooltip?.getActiveElements?.();
      if (!a || !a.length || chart.config.type !== "line") return;
      const x = a[0].element.x, { top, bottom } = chart.chartArea, ctx = chart.ctx;
      ctx.save(); ctx.strokeStyle = tokens().axis; ctx.lineWidth = 1;
      ctx.beginPath(); ctx.moveTo(x + .5, top); ctx.lineTo(x + .5, bottom); ctx.stroke(); ctx.restore();
    },
  };
  // the value at the tip of each horizontal bar (a stacked bar shows its total), on the surface colour so a reference
  // line behind it doesn't cross the digits
  const tipLabels = {
    id: "tipLabels",
    afterDatasetsDraw(chart, _args, opts) {
      if (chart.options.indexAxis !== "y" || opts.display === false) return;
      const t = tokens(), ctx = chart.ctx, x = chart.scales.x, sets = chart.data.datasets, show = opts.format || fmt;
      ctx.save(); ctx.font = `600 12px ${t.font}`; ctx.textBaseline = "middle";
      chart.getDatasetMeta(0).data.forEach((bar, i) => {
        const total = sets.reduce((sum, d) => sum + (d.data[i] || 0), 0), text = show(total, i);
        const px = x.getPixelForValue(total) + 6, w = ctx.measureText(text).width;
        ctx.fillStyle = t.surface; ctx.fillRect(px - 3, bar.y - 8, w + 6, 16);
        ctx.fillStyle = t.text2; ctx.fillText(text, px, bar.y);
      });
      ctx.restore();
    },
  };
  // a dashed reference line across a horizontal bar chart (an average), behind the bars, labelled above them
  const refLine = {
    id: "refLine",
    beforeDatasetsDraw(chart, _args, opts) {
      if (opts.value == null) return;
      const t = tokens(), ctx = chart.ctx, { top, bottom } = chart.chartArea;
      const px = Math.round(chart.scales.x.getPixelForValue(opts.value)) + .5;
      ctx.save(); ctx.strokeStyle = t.text2; ctx.lineWidth = 1.5; ctx.setLineDash([5, 4]);
      ctx.beginPath(); ctx.moveTo(px, top - 4); ctx.lineTo(px, bottom); ctx.stroke();
      ctx.setLineDash([]); ctx.fillStyle = t.text2; ctx.font = `600 11px ${t.font}`;
      ctx.textAlign = "center"; ctx.textBaseline = "bottom"; ctx.fillText(opts.label || "", px, top - 6);
      ctx.restore();
    },
  };

  // changes in what Job Radar tracks (config's market_events): a dashed line on the day, under the data line, topped by
  // a badge numbered as in the key under the chart; the tooltip of that day names them
  const BADGE = 8;  // radius
  function eventMarks(rows, events) {
    const at = new Map(rows.map((r, i) => [r[0], i]));
    const marks = (events || []).filter(e => at.has(e.day)).map(e => ({ ...e, i: at.get(e.day) }));
    const plugin = {
      id: "events",
      beforeDatasetsDraw(chart) {
        if (!marks.length) return;
        const t = tokens(), ctx = chart.ctx, { top, bottom } = chart.chartArea, x = i => chart.scales.x.getPixelForValue(i);
        ctx.save();
        ctx.strokeStyle = t.text2; ctx.lineWidth = 1.5; ctx.setLineDash([6, 4]);
        for (const i of new Set(marks.map(m => m.i))) {
          const px = Math.round(x(i)) + .5;
          ctx.beginPath(); ctx.moveTo(px, top - 4); ctx.lineTo(px, bottom); ctx.stroke();
        }
        ctx.setLineDash([]); ctx.font = `600 10.5px ${t.font}`; ctx.textAlign = "center"; ctx.textBaseline = "middle";
        let prev = -Infinity;
        for (const m of marks) {  // date order; a badge that would touch the one before steps right
          const cx = Math.max(x(m.i), prev + 2 * BADGE + 3), cy = top - BADGE - 4;
          prev = cx;
          ctx.fillStyle = t.text2; ctx.beginPath(); ctx.arc(cx, cy, BADGE, 0, 2 * Math.PI); ctx.fill();
          ctx.fillStyle = t.surface; ctx.fillText(String(m.n), cx, cy + .5);
        }
        ctx.restore();
      },
    };
    const footer = items => marks.filter(m => m.i === items[0].dataIndex)
      .flatMap(m => [`${m.n} · ${m.label}`, ...wrap(m.detail)]);
    return { marks, plugin, footer };
  }
  function wrap(s, width = 46) {  // tooltips don't wrap on their own
    const lines = [];
    for (const w of String(s || "").split(/\s+/).filter(Boolean)) {
      const last = lines.length - 1;
      if (last >= 0 && (lines[last] + " " + w).length <= width) lines[last] += " " + w; else lines.push(w);
    }
    return lines;
  }

  function base(t) {
    return {
      maintainAspectRatio: false, animation: { duration: 400 },
      layout: { padding: { right: 8 } },
      interaction: { mode: "index", intersect: false },
      plugins: {
        legend: { display: false },
        tooltip: {
          backgroundColor: t.surface, borderColor: t.border, borderWidth: 1, padding: 10, cornerRadius: 8,
          titleColor: t.muted, titleFont: { weight: "500", size: 12 }, bodyColor: t.text, bodyFont: { weight: "600", size: 13 },
          displayColors: false, caretSize: 0,
        },
      },
    };
  }
  const axis = (t, extra = {}) => ({
    grid: { color: t.grid, drawTicks: false }, border: { display: false },
    ticks: { color: t.muted, padding: 8, font: { size: 11.5 } }, ...extra,
  });
  // the tooltip of a stacked chart: a swatch per part, the total in the footer
  const partsTooltip = t => ({
    displayColors: true, boxWidth: 10, boxHeight: 10, boxPadding: 4, bodyFont: { weight: "500", size: 12.5 },
    footerColor: t.muted, footerFont: { weight: "500", size: 12 },
  });
  const swatch = i => ({ backgroundColor: i.dataset.backgroundColor, borderColor: i.dataset.backgroundColor,
                         borderWidth: 0, borderRadius: 2 });

  function lineChart(id, rows, unit, { events } = {}) {
    const el = document.getElementById(id); if (!el) return;
    const t = tokens(), ev = eventMarks(rows, events);
    charts.push(new Chart(el, {
      type: "line",
      data: { labels: rows.map(r => r[0]), datasets: [{ data: rows.map(r => r[1]), borderColor: t.series, borderWidth: 2,
        backgroundColor: wash(t.series, .1), fill: "origin", tension: .3, pointRadius: 0, pointHoverRadius: 5,
        pointHoverBackgroundColor: t.series, pointHoverBorderColor: t.surface, pointHoverBorderWidth: 2,
        borderCapStyle: "round", borderJoinStyle: "round" }] },
      options: { ...base(t),
        layout: { padding: { right: 8, top: ev.marks.length ? 2 * BADGE + 6 : 0 } },
        scales: {
          x: axis(t, { grid: { display: false }, ticks: { color: t.muted, maxRotation: 0, autoSkipPadding: 24, font: { size: 11.5 },
                 callback(v) { return day(this.getLabelForValue(v)); } } }),
          y: axis(t, { beginAtZero: true, ticks: { color: t.muted, padding: 8, precision: 0, maxTicksLimit: 6, font: { size: 11.5 } } }),
        },
        plugins: { ...base(t).plugins, tooltip: { ...base(t).plugins.tooltip,
          footerColor: t.text2, footerFont: { weight: "500", size: 12 }, footerMarginTop: 8, footerSpacing: 3,
          callbacks: { title: i => day(i[0].label), label: i => `${fmt(i.parsed.y)} ${unit}`, footer: ev.footer } } } },
      plugins: [crosshair, ev.plugin],
    }));
  }

  // columns: days by default (labels thinned to fit); `color(row)` names each column's colour, `tick`/`title` label the
  // x axis and the tooltip, `everyTick` keeps a short scale's every label
  function columnChart(id, rows, unit, { color, tick = day, title = day, xTitle, everyTick = false } = {}) {
    const el = document.getElementById(id); if (!el) return;
    const t = tokens(), fill = color ? rows.map(r => t.paint(color(r))) : t.series;
    charts.push(new Chart(el, {
      type: "bar",
      data: { labels: rows.map(r => r[0]), datasets: [{ data: rows.map(r => r[1]), backgroundColor: fill,
        hoverBackgroundColor: color ? fill : wash(t.series, .75), borderRadius: 4, borderSkipped: "start", maxBarThickness: 24,
        barPercentage: .78, categoryPercentage: 1 }] },
      options: { ...base(t),
        scales: {
          x: axis(t, { grid: { display: false }, ticks: { color: t.muted, maxRotation: 0, autoSkip: !everyTick, autoSkipPadding: 24,
                 font: { size: 11.5 }, callback(v) { return tick(this.getLabelForValue(v)); } },
                 title: { display: !!xTitle, text: xTitle, color: t.muted, font: { size: 11.5 }, padding: { top: 6 } } }),
          y: axis(t, { beginAtZero: true, ticks: { color: t.muted, padding: 8, precision: 0, maxTicksLimit: 6, font: { size: 11.5 } } }),
        },
        plugins: { ...base(t).plugins, tooltip: { ...base(t).plugins.tooltip,
          callbacks: { title: i => title(i[0].label), label: i => `${fmt(i.parsed.y)} ${unit}` } } } },
    }));
  }

  // stacked columns (spec: series + rows), a 2px surface gap between the parts; `tick`/`title` label the x axis and
  // the tooltip, `xTitle` names the axis
  function stackedColumnChart(id, spec, unit, { tick = s => s, title = s => s, xTitle, everyTick = true } = {}) {
    const el = document.getElementById(id); if (!el) return;
    const t = tokens(), rows = spec.rows, totals = rows.map(r => r[1].reduce((a, b) => a + b, 0));
    charts.push(new Chart(el, {
      type: "bar",
      data: { labels: rows.map(r => r[0]), datasets: spec.series.map((s, k) => {
        const c = t.paint(s.color);
        return { label: s.label, data: rows.map(r => r[1][k]), backgroundColor: c, hoverBackgroundColor: c,
                 borderColor: t.surface, borderWidth: { top: 2 }, borderRadius: 4, borderSkipped: "start",
                 maxBarThickness: 32, barPercentage: .72, categoryPercentage: 1 };
      }) },
      options: { ...base(t),
        scales: {
          x: axis(t, { stacked: true, grid: { display: false }, ticks: { color: t.muted, maxRotation: 0, autoSkip: !everyTick,
                 autoSkipPadding: 16, font: { size: 11.5 }, callback(v) { return tick(this.getLabelForValue(v)); } },
                 title: { display: !!xTitle, text: xTitle, color: t.muted, font: { size: 11.5 }, padding: { top: 6 } } }),
          y: axis(t, { stacked: true, beginAtZero: true,
                 ticks: { color: t.muted, padding: 8, precision: 0, maxTicksLimit: 6, font: { size: 11.5 } } }),
        },
        plugins: { ...base(t).plugins, tooltip: { ...base(t).plugins.tooltip,
          ...partsTooltip(t), filter: i => i.parsed.y > 0,
          callbacks: { title: i => title(i[0].label), label: i => `${i.dataset.label}: ${fmt(i.parsed.y)}`,
                       labelColor: swatch,
                       footer: items => `${fmt(totals[items[0].dataIndex])} ${unit}` } } } },
    }));
  }

  // horizontal bars in the order the server sends them; `max` fixes the scale (scores out of 10), `ref` draws a dashed
  // reference line ({value, label}), `format` writes the value at each tip, `ticks: false` hides the labels, `verbatim`
  // keeps them as sent (file names, hosts: no capital letter), only shortened
  function barChart(id, rows, { color, format = fmt, max, ref, ticks = true, verbatim = false,
                                label = i => `${fmt(i.parsed.x)} open jobs` } = {}) {
    const el = document.getElementById(id); if (!el) return;
    const t = tokens(), fill = color ? rows.map(r => t.paint(color(r))) : t.series;
    const labels = rows.map(r => (verbatim ? short : nice)(r[0]));
    charts.push(new Chart(el, {
      type: "bar",
      data: { labels, datasets: [{ data: rows.map(r => r[1]), backgroundColor: fill,
        hoverBackgroundColor: color ? fill : wash(t.series, .75), borderRadius: 4, borderSkipped: "start", maxBarThickness: 20,
        barPercentage: .72, categoryPercentage: 1 }] },
      options: { ...base(t), indexAxis: "y", interaction: { mode: "nearest", axis: "y", intersect: false },
        layout: { padding: { right: 52, top: ref ? 18 : 0 } },
        scales: {
          x: { display: false, beginAtZero: true, ...(max ? { max } : { suggestedMax: Math.max(...rows.map(r => r[1]), 1) * 1.04 }) },
          y: axis(t, { grid: { display: false }, ticks: { display: ticks, color: t.text2, padding: 6, font: { size: 12.5 } } }),
        },
        plugins: { ...base(t).plugins, tipLabels: { format }, refLine: ref || {},
          tooltip: { ...base(t).plugins.tooltip, callbacks: { label } } } },
      plugins: [tipLabels, refLine],
    }));
  }

  // horizontal stacked bars (spec: series + rows): a 2px surface gap between the parts, the total at the tip, every
  // part in the tooltip. `percent` draws each bar as shares of its own total (rows of different units side by side);
  // `verbatim` as in barChart
  function stackedBarChart(id, spec, unit, { percent = false, ticks = true, verbatim = false } = {}) {
    const el = document.getElementById(id); if (!el) return;
    const t = tokens(), rows = spec.rows, totals = rows.map(r => r[1].reduce((a, b) => a + b, 0));
    const value = (r, k, i) => percent ? (totals[i] ? 100 * r[1][k] / totals[i] : 0) : r[1][k];
    const units = Array.isArray(unit) ? unit : rows.map(() => unit);  // percent bars: one unit per bar
    const labels = rows.map(r => (verbatim ? short : nice)(r[0]));
    charts.push(new Chart(el, {
      type: "bar",
      data: { labels, datasets: spec.series.map((s, k) => {
        const c = t.paint(s.color);
        return { label: s.label, data: rows.map((r, i) => value(r, k, i)), backgroundColor: c, hoverBackgroundColor: c,
                 borderColor: t.surface, borderWidth: { right: 2 }, borderRadius: 4, borderSkipped: "start",
                 maxBarThickness: percent ? 28 : 20, barPercentage: .72, categoryPercentage: 1 };
      }) },
      options: { ...base(t), indexAxis: "y", interaction: { mode: "index", axis: "y", intersect: false },
        layout: { padding: { right: percent ? 8 : 44 } },
        scales: {
          x: { display: false, stacked: true, beginAtZero: true,
               ...(percent ? { max: 100 } : { suggestedMax: Math.max(...totals, 1) * 1.04 }) },
          y: axis(t, { stacked: true, grid: { display: false }, ticks: { display: ticks, color: t.text2, padding: 6, font: { size: 12.5 } } }),
        },
        plugins: { ...base(t).plugins, tipLabels: { display: !percent }, tooltip: { ...base(t).plugins.tooltip,
          ...partsTooltip(t), filter: i => i.parsed.x > 0,
          callbacks: { label: i => percent
                         ? `${i.dataset.label}: ${fmt(rows[i.dataIndex][1][i.datasetIndex])} (${Math.round(i.parsed.x)}%)`
                         : `${i.dataset.label}: ${fmt(i.parsed.x)}`,
                       labelColor: swatch,
                       footer: items => `${fmt(totals[items[0].dataIndex])} ${units[items[0].dataIndex]}` } } } },
      plugins: [tipLabels],
    }));
  }

  // the page's drawing, run once the web font is ready (labels are measured with it) and on every theme switch
  const drawers = [];
  const api = { lineChart, columnChart, stackedColumnChart, barChart, stackedBarChart, day, fmt, nice };
  function render() {
    charts.splice(0).forEach(c => c.destroy());
    Chart.defaults.font.family = tokens().font;
    drawers.forEach(fn => fn(api));
  }
  const ready = document.fonts ? document.fonts.ready : Promise.resolve();
  function draw(fn) {
    drawers.push(fn);
    if (drawers.length === 1) ready.then(render);
  }
  document.addEventListener("themechange", () => { if (drawers.length) render(); });

  // chart ⇄ table per card
  document.addEventListener("click", e => {
    const b = e.target.closest(".chart-card [data-view]"); if (!b) return;
    const card = b.closest(".chart-card");
    card.classList.toggle("as-table", b.dataset.view === "table");
    b.parentElement.querySelectorAll("[data-view]").forEach(x => x.setAttribute("aria-pressed", String(x === b)));
  });

  window.JRCharts = { draw };
})();
