// Market index chart with phase markers, from /api/market-index.
(function () {
  const COLORS = { alliance: "#3b82f6", horde: "#dc2626", neutral: "#d97706" };
  const LABELS = { alliance: "Alliance", horde: "Horde", neutral: "Blackwater" };

  function markers(phases) {
    return {
      hooks: {
        draw: [u => {
          const ctx = u.ctx;
          const now = Date.now() / 1000;
          const [xmin, xmax] = [u.scales.x.min, u.scales.x.max];
          ctx.save();
          ctx.font = `${11 * devicePixelRatio}px system-ui`;
          for (const p of phases) {
            const ts = p.start;
            if (ts < xmin || ts > xmax) continue;
            const x = Math.round(u.valToPos(ts, "x", true));
            ctx.strokeStyle = p.kind === "event" ? "#16a34a" : "#9333ea";
            ctx.setLineDash(ts > now ? [6, 6] : []);
            ctx.lineWidth = devicePixelRatio;
            ctx.beginPath();
            ctx.moveTo(x, u.bbox.top);
            ctx.lineTo(x, u.bbox.top + u.bbox.height);
            ctx.stroke();
            ctx.fillStyle = ctx.strokeStyle;
            const label = p.name.length > 22 ? p.name.slice(0, 21) + "…" : p.name;
            ctx.fillText(label, x + 4 * devicePixelRatio, u.bbox.top + 12 * devicePixelRatio);
          }
          ctx.restore();
        }],
      },
    };
  }

  document.addEventListener("DOMContentLoaded", async () => {
    const el = document.getElementById("market");
    if (!el) return;
    const { houses, phases } = await (await fetch("/api/market-index")).json();
    const names = Object.keys(houses).filter(h => houses[h].length);
    if (!names.length) { el.innerHTML = '<p class="empty">Ingen data ennå.</p>'; return; }
    const times = [...new Set(names.flatMap(h => houses[h].map(r => r[0])))].sort((a, b) => a - b);
    // Stretch the x axis to the last calendar date so upcoming phases show.
    const last = Math.max(times[times.length - 1], ...phases.map(p => p.start + 3 * 86400));
    const data = [times.concat(last > times[times.length - 1] ? [last] : [])];
    const series = [{}];
    for (const h of names) {
      const byDay = new Map(houses[h]);
      data.push(data[0].map(t => byDay.has(t) ? byDay.get(t) : null));
      series.push({ label: LABELS[h], stroke: COLORS[h], width: 2, value: (u, v) => v == null ? "–" : v.toFixed(2) });
    }
    const opts = {
      width: el.clientWidth, height: 300, series, plugins: [markers(phases)],
      axes: [{}, { values: (u, v) => v.map(x => x.toFixed(2)) }],
    };
    const plot = new uPlot(opts, data, el);
    new ResizeObserver(() => plot.setSize({ width: el.clientWidth, height: 300 })).observe(el);
  });
})();
