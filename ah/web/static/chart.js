// Price charts for the item page, drawn with uPlot from /api/item/{id}/series.
(function () {
  const COLORS = { alliance: "#3b82f6", horde: "#dc2626", neutral: "#d97706" };
  const LABELS = { alliance: "Alliance", horde: "Horde", neutral: "Blackwater" };

  function gold(c) {
    if (c == null) return "–";
    const g = c / 10000;
    return g >= 1 ? g.toFixed(2) + "g" : (c / 100).toFixed(0) + "s";
  }

  // Merge each house's [ts, minp, mkt, qty] rows onto one shared time axis.
  function align(series, key) {
    const houses = Object.keys(series).filter(h => series[h][key].length);
    const times = [...new Set(houses.flatMap(h => series[h][key].map(r => r[0])))].sort((a, b) => a - b);
    const index = new Map(times.map((t, i) => [t, i]));
    const data = [times];
    const cfg = [{}];
    for (const h of houses) {
      const mkt = new Array(times.length).fill(null);
      const minp = new Array(times.length).fill(null);
      const qty = new Array(times.length).fill(null);
      for (const [t, mi, mk, q] of series[h][key]) {
        const i = index.get(t);
        mkt[i] = mk; minp[i] = mi; qty[i] = q;
      }
      data.push(mkt, minp, qty);
      cfg.push(
        { label: LABELS[h] + " marked", stroke: COLORS[h], width: 2, value: (u, v) => gold(v), scale: "g", spanGaps: true },
        { label: LABELS[h] + " laveste", stroke: COLORS[h], dash: [4, 4], width: 1, value: (u, v) => gold(v), scale: "g", spanGaps: true },
        { label: LABELS[h] + " antall", stroke: "rgba(120,120,120,.5)", fill: "rgba(120,120,120,.08)", width: 1, scale: "q", spanGaps: true },
      );
    }
    return { data, cfg, empty: times.length === 0 };
  }

  function draw(el, series, key) {
    const { data, cfg, empty } = align(series, key);
    if (empty) { el.innerHTML = '<p class="empty">Ingen data ennå.</p>'; return; }
    const opts = {
      width: el.clientWidth, height: 320, series: cfg,
      scales: { g: { auto: true }, q: { auto: true } },
      axes: [
        {},
        { scale: "g", values: (u, vals) => vals.map(gold), size: 70 },
        { scale: "q", side: 1, grid: { show: false } },
      ],
    };
    const plot = new uPlot(opts, data, el);
    new ResizeObserver(() => plot.setSize({ width: el.clientWidth, height: 320 })).observe(el);
  }

  document.addEventListener("DOMContentLoaded", async () => {
    const daily = document.getElementById("daily");
    if (!daily) return;
    const series = await (await fetch(`/api/item/${daily.dataset.item}/series`)).json();
    draw(daily, series, "daily");
    draw(document.getElementById("hourly"), series, "hourly");
  });
})();
