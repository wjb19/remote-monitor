/* Remote Monitor Lab dashboard */

const MARKER_ICON = {
  gateway: "📡",
  station: "📡",
  camera: "📷",
  switch: "⏻",
  sensor: "📟",
  spring: "💧",
  tree: "🌳",
  water: "🌊",
  trail: "🥾",
  interest: "📍",
  hazard: "⚠",
  camp: "⛺",
  other: "•",
};

let cachedStatus = null;
let cachedMetrics = [];
let cachedStations = [];
let cachedSwitches = [];
let map = null;
let gpsLayer = null;
let featureLayer = null;
let stationLayer = null;
let switchLayer = null;
let featureMarkers = new Map();
let stationMarkers = new Map();
let switchMarkers = new Map();
let mapReady = false;
let draftMarker = null;
let mapUserMoved = false;
let lastGatewayFocusKey = "";
let stationUiReady = false;

const SERIES_COLORS = ["#7dcea0", "#e6c07b", "#7aa2ce", "#c4a35a", "#d08770", "#a3be8c", "#b48ead", "#88c0d0"];
const SERIES_PREF_KEY = "rmlab.series.layout";

function escapeHtml(s) {
  return String(s)
    .replaceAll("&", "&amp;")
    .replaceAll("<", "&lt;")
    .replaceAll(">", "&gt;")
    .replaceAll('"', "&quot;");
}

function badge(ok) {
  return ok
    ? '<span class="ok">ok</span>'
    : '<span class="bad">down</span>';
}

function card(title, rows) {
  const body = rows
    .map(
      ([k, v]) =>
        `<div class="row"><span class="muted">${k}</span><span>${v}</span></div>`
    )
    .join("");
  return `<article class="card"><h3>${title}</h3>${body}</article>`;
}

function fmtBytesGb(disk) {
  if (!disk || !disk.ok) return disk && disk.error ? escapeHtml(disk.error) : "—";
  return `${disk.free_gb} GB free / ${disk.total_gb} GB (${disk.used_pct}% used)`;
}

function formatLocation(loc) {
  if (!loc || loc.latitude == null || loc.longitude == null) return "—";
  const lat = Number(loc.latitude);
  const lon = Number(loc.longitude);
  if (!Number.isFinite(lat) || !Number.isFinite(lon)) return "—";
  const ns = lat >= 0 ? "N" : "S";
  const ew = lon >= 0 ? "E" : "W";
  let text = `${Math.abs(lat).toFixed(5)}° ${ns}, ${Math.abs(lon).toFixed(5)}° ${ew}`;
  if (loc.altitude_m != null && Number.isFinite(Number(loc.altitude_m))) {
    text += `, ${Number(loc.altitude_m).toFixed(0)} m`;
  }
  return escapeHtml(text);
}

function formatTemp(metric, fallback) {
  if (metric && metric.value != null) return `${Number(metric.value).toFixed(1)} °C`;
  if (fallback != null) return `${Number(fallback).toFixed(1)} °C`;
  return "—";
}

function formatVdd(metric, fallback) {
  if (metric && metric.value != null) return `${Number(metric.value).toFixed(2)} V`;
  if (fallback != null) return `${Number(fallback).toFixed(2)} V`;
  return "—";
}

function jetsonBody(status) {
  return (status && status.jetson && status.jetson.body) || {};
}

function tk1Body(status) {
  if (status && status.tk1 && typeof status.tk1 === "object") return status.tk1;
  return jetsonBody(status).tk1 || {};
}

function isStationTabId(id) {
  if (!id) return false;
  return (cachedStations || []).some((s) => s.id === id);
}

/* -------- tabs -------- */

function activateTab(id) {
  document.querySelectorAll(".tab").forEach((t) => {
    const on = t.dataset.tab === id;
    t.classList.toggle("active", on);
    t.setAttribute("aria-selected", on ? "true" : "false");
  });
  document.querySelectorAll(".tab-panel").forEach((panel) => {
    const on = panel.id === `tab-${id}`;
    panel.classList.toggle("active", on);
    panel.hidden = !on;
  });
  if (id === "map") ensureMap();
  if (id === "series") loadSeriesTab();
  if (id === "lora") loadLoraTab();
  if (id === "photos") loadPhotosTab();
  if (id === "events") loadEventsTab();
  if (id === "reports") loadReportsTab();
  if (id === "switches") loadSwitchesTab();
  if (id === "cameras") {
    loadCameras();
    if (cachedStatus) renderEdgeEvents(cachedStatus.edge_events || []);
  }
  if (id === "hub") {
    loadCameras();
    if (cachedStatus) renderHub(cachedStatus);
  }
  if (isStationTabId(id) && cachedStatus) {
    renderStationPanel(id, cachedStatus);
  }
}

function bindTabs() {
  document.querySelector(".tabs").addEventListener("click", (ev) => {
    const tab = ev.target.closest(".tab");
    if (!tab || !tab.dataset.tab) return;
    activateTab(tab.dataset.tab);
  });
}

/* -------- charts -------- */

function drawSeries(canvasId, points, opts = {}) {
  const canvas = document.getElementById(canvasId);
  if (!canvas) return;
  const ctx = canvas.getContext("2d");
  const w = canvas.width;
  const h = canvas.height;
  ctx.clearRect(0, 0, w, h);
  ctx.strokeStyle = "rgba(232,239,233,0.15)";
  ctx.strokeRect(0.5, 0.5, w - 1, h - 1);
  const seriesList = opts.series
    ? opts.series.filter((s) => s && Array.isArray(s.points) && s.points.length)
    : points && points.length
      ? [{ points, color: opts.color, scale: opts.scale }]
      : [];
  if (!seriesList.length) {
    ctx.fillStyle = "#9aafa3";
    ctx.fillText(opts.empty || "No samples yet", 16, 24);
    return;
  }
  const scaled = seriesList.map((s) => {
    const scale = s.scale || opts.scale || ((v) => v);
    return s.points.map((p) => scale(p.value));
  });
  let min = Math.min(...scaled.flat());
  let max = Math.max(...scaled.flat());
  if (opts.threshold != null) {
    min = Math.min(min, opts.threshold);
    max = Math.max(max, opts.threshold);
  }
  if (max - min < 1e-9) {
    min -= 0.5;
    max += 0.5;
  }
  const pad = (max - min) * 0.08;
  min -= pad;
  max += pad;
  const xAt = (i, n) => (i / Math.max(1, n - 1)) * (w - 20) + 10;
  const yAt = (v) => h - 10 - ((v - min) / (max - min)) * (h - 20);
  if (opts.threshold != null) {
    ctx.strokeStyle = "#d87a6a";
    ctx.setLineDash([4, 4]);
    ctx.beginPath();
    ctx.moveTo(10, yAt(opts.threshold));
    ctx.lineTo(w - 10, yAt(opts.threshold));
    ctx.stroke();
    ctx.setLineDash([]);
  }
  const colors = ["#e6c07b", "#7aa2ce", "#c4a35a", "#7dcea0"];
  scaled.forEach((vals, si) => {
    ctx.strokeStyle = seriesList[si].color || opts.color || colors[si % colors.length];
    ctx.lineWidth = 2;
    ctx.beginPath();
    vals.forEach((v, i) => {
      const x = xAt(i, vals.length);
      const y = yAt(v);
      if (i === 0) ctx.moveTo(x, y);
      else ctx.lineTo(x, y);
    });
    ctx.stroke();
  });
  if (opts.labelLatest) {
    const primary = scaled[0];
    ctx.fillStyle = "#9aafa3";
    ctx.fillText(opts.labelLatest(primary[primary.length - 1], scaled), 16, 24);
  }
}

function metricValue(point) {
  return point && point.value != null ? Number(point.value) : null;
}

function fmtAmbient(c) {
  return c == null || !Number.isFinite(c) ? "—" : `${c.toFixed(1)} °C`;
}

function preferMetrics(metrics) {
  const preferred = [
    "lora_e5.temperature_c",
    "node.temperature_c",
    "tk1.tboard_c",
    "jetson.tboard_c",
    "tk1.tcpu_c",
    "jetson.tcpu_c",
    "lora_e5.vdd_v",
    "jetson.voltage_in",
    "tk1.supply_current_a",
  ];
  const rest = metrics.filter((m) => !preferred.includes(m)).sort();
  return preferred.filter((m) => metrics.includes(m)).concat(rest);
}

async function fetchSeries(metric, sinceS = 3600) {
  const data = await fetch(
    `/api/telemetry/series?metric=${encodeURIComponent(metric)}&since_s=${sinceS}`
  ).then((r) => r.json());
  return data.points || [];
}

/* -------- series tab -------- */

function readSeriesPrefs() {
  try {
    return JSON.parse(localStorage.getItem(SERIES_PREF_KEY) || "{}") || {};
  } catch (_) {
    return {};
  }
}

function writeSeriesPrefs(patch) {
  const next = { ...readSeriesPrefs(), ...patch };
  localStorage.setItem(SERIES_PREF_KEY, JSON.stringify(next));
}

function seriesLayout() {
  return document.getElementById("series-layout").value === "matrix" ? "matrix" : "single";
}

function applySeriesLayoutUi() {
  const matrix = seriesLayout() === "matrix";
  document.getElementById("series-metric-wrap").hidden = matrix;
  document.getElementById("series-cols-wrap").hidden = !matrix;
  document.getElementById("series-rows-wrap").hidden = !matrix;
  document.getElementById("series-single").hidden = matrix;
  document.getElementById("series-matrix").hidden = !matrix;
  document.getElementById("series-matrix-meta").hidden = !matrix;
  document.getElementById("series-cols-wrap").classList.toggle("compact", matrix);
  document.getElementById("series-rows-wrap").classList.toggle("compact", matrix);
}

function restoreSeriesPrefs() {
  const prefs = readSeriesPrefs();
  const layout = document.getElementById("series-layout");
  const cols = document.getElementById("series-cols");
  const rows = document.getElementById("series-rows");
  const windowSel = document.getElementById("series-window");
  if (prefs.layout === "matrix" || prefs.layout === "single") layout.value = prefs.layout;
  if (prefs.cols && [...cols.options].some((o) => o.value === String(prefs.cols))) {
    cols.value = String(prefs.cols);
  }
  if (prefs.rows != null && [...rows.options].some((o) => o.value === String(prefs.rows))) {
    rows.value = String(prefs.rows);
  }
  if (prefs.window && [...windowSel.options].some((o) => o.value === String(prefs.window))) {
    windowSel.value = String(prefs.window);
  }
  applySeriesLayoutUi();
}

async function loadSeriesTab() {
  const select = document.getElementById("series-metric");
  const current = select.value || readSeriesPrefs().metric || "";
  try {
    const data = await fetch("/api/telemetry/metrics").then((r) => r.json());
    const metrics = preferMetrics(data.metrics || []);
    cachedMetrics = metrics;
    select.innerHTML = metrics.length
      ? metrics.map((m) => `<option value="${escapeHtml(m)}">${escapeHtml(m)}</option>`).join("")
      : `<option value="">No metrics yet</option>`;
    if (current && metrics.includes(current)) select.value = current;
    else if (metrics.includes("lora_e5.temperature_c")) select.value = "lora_e5.temperature_c";
    else if (metrics.includes("node.temperature_c")) select.value = "node.temperature_c";
    else if (metrics.includes("tk1.tboard_c")) select.value = "tk1.tboard_c";
    else if (metrics.includes("jetson.tboard_c")) select.value = "jetson.tboard_c";
    else if (metrics.includes("jetson.voltage_in")) select.value = "jetson.voltage_in";
  } catch (err) {
    cachedMetrics = [];
    select.innerHTML = `<option value="">${escapeHtml(err.message)}</option>`;
  }
  if (cachedStatus) renderAmbient(cachedStatus);
  await refreshSeriesView();
}

function stationLatestTemp(station) {
  const board = station.latest && station.latest.tboard_c;
  const cpu = station.latest && station.latest.tcpu_c;
  return {
    board: metricValue(board),
    cpu: metricValue(cpu),
    seen: board && board.ts ? board.ts : cpu && cpu.ts ? cpu.ts : null,
  };
}

function renderAmbient(status) {
  const root = document.getElementById("ambient-cards");
  if (!root) return;
  const tel = (status && status.telemetry) || {};
  const e5Temp = metricValue(tel.lora_e5_temperature_c);
  const e5Vdd = metricValue(tel.lora_e5_vdd_v);
  const cards = [
    card("LoRa-E5 die", [
      ["Temperature", fmtAmbient(e5Temp)],
      ["VDDA", e5Vdd == null ? "—" : `${e5Vdd.toFixed(2)} V`],
      ["Metric", "lora_e5.temperature_c"],
      [
        "Seen",
        tel.lora_e5_temperature_c
          ? new Date(tel.lora_e5_temperature_c.ts * 1000).toLocaleTimeString()
          : "—",
      ],
    ]),
  ];
  (status.stations || cachedStations || []).forEach((station) => {
    const temps = stationLatestTemp(station);
    cards.push(
      card(escapeHtml(station.label || station.id), [
        ["Board", fmtAmbient(temps.board)],
        ["CPU", fmtAmbient(temps.cpu)],
        ["Platform", escapeHtml(station.platform_label || station.platform || "—")],
        ["Seen", temps.seen ? new Date(temps.seen * 1000).toLocaleTimeString() : "—"],
      ])
    );
  });
  root.innerHTML = cards.join("");
}

async function refreshSeriesView() {
  applySeriesLayoutUi();
  if (seriesLayout() === "matrix") return refreshSeriesMatrix();
  return refreshSeriesChart();
}

async function refreshSeriesChart() {
  const metric = document.getElementById("series-metric").value;
  const since = document.getElementById("series-window").value;
  const meta = document.getElementById("series-meta");
  writeSeriesPrefs({ layout: "single", metric, window: since });
  if (!metric) {
    drawSeries("series-chart", [], { empty: "No metric selected" });
    meta.textContent = "";
    return;
  }
  try {
    const data = await fetch(
      `/api/telemetry/series?metric=${encodeURIComponent(metric)}&since_s=${since}&limit=5000`
    ).then((r) => r.json());
    const points = data.points || [];
    drawSeries("series-chart", points, {
      color: "#7dcea0",
      empty: `No points for ${metric}`,
      labelLatest: (v) => `${metric}: ${Number(v).toPrecision(4)}`,
    });
    meta.textContent = points.length
      ? `${points.length} points · latest ${new Date(points[points.length - 1].ts * 1000).toLocaleString()}`
      : "No points in this window";
  } catch (err) {
    drawSeries("series-chart", [], { empty: err.message });
    meta.textContent = err.message;
  }
}

function matrixCanvasSize(cols) {
  const n = Math.max(1, Number(cols) || 2);
  if (n >= 4) return { w: 420, h: 140 };
  if (n === 3) return { w: 520, h: 150 };
  if (n === 1) return { w: 1100, h: 220 };
  return { w: 640, h: 160 };
}

async function refreshSeriesMatrix() {
  const root = document.getElementById("series-matrix");
  const meta = document.getElementById("series-matrix-meta");
  const since = document.getElementById("series-window").value;
  const cols = Number(document.getElementById("series-cols").value) || 2;
  const maxRows = Number(document.getElementById("series-rows").value);
  writeSeriesPrefs({ layout: "matrix", cols, rows: maxRows, window: since });
  root.dataset.cols = String(cols);
  const metrics = cachedMetrics.slice();
  if (!metrics.length) {
    root.innerHTML = `<p class="muted">No metrics yet.</p>`;
    meta.textContent = "";
    return;
  }
  const limit = maxRows > 0 ? cols * maxRows : metrics.length;
  const shown = metrics.slice(0, limit);
  const hidden = Math.max(0, metrics.length - shown.length);
  const { w, h } = matrixCanvasSize(cols);
  root.innerHTML = shown
    .map(
      (metric, i) => `
      <article class="series-tile" data-metric="${escapeHtml(metric)}" tabindex="0" role="button" aria-label="Open ${escapeHtml(metric)}">
        <div class="series-tile-head">
          <strong title="${escapeHtml(metric)}">${escapeHtml(metric)}</strong>
          <span class="muted" data-latest>—</span>
        </div>
        <canvas id="matrix-chart-${i}" width="${w}" height="${h}" aria-label="${escapeHtml(metric)} chart"></canvas>
      </article>`
    )
    .join("");

  root.querySelectorAll(".series-tile").forEach((tile) => {
    const open = () => {
      const metric = tile.dataset.metric;
      document.getElementById("series-layout").value = "single";
      document.getElementById("series-metric").value = metric;
      writeSeriesPrefs({ layout: "single", metric });
      applySeriesLayoutUi();
      refreshSeriesChart();
    };
    tile.addEventListener("click", open);
    tile.addEventListener("keydown", (ev) => {
      if (ev.key === "Enter" || ev.key === " ") {
        ev.preventDefault();
        open();
      }
    });
  });

  meta.textContent = `Loading ${shown.length} of ${metrics.length} metrics…`;
  const results = await Promise.all(
    shown.map(async (metric, i) => {
      try {
        const data = await fetch(
          `/api/telemetry/series?metric=${encodeURIComponent(metric)}&since_s=${since}&limit=2500`
        ).then((r) => r.json());
        const points = data.points || [];
        drawSeries(`matrix-chart-${i}`, points, {
          color: SERIES_COLORS[i % SERIES_COLORS.length],
          empty: "No points",
          labelLatest: (v) => Number(v).toPrecision(4),
        });
        const latestEl = root.querySelector(`[data-metric="${CSS.escape(metric)}"] [data-latest]`);
        if (latestEl && points.length) {
          latestEl.textContent = Number(points[points.length - 1].value).toPrecision(4);
        }
        return points.length;
      } catch (err) {
        drawSeries(`matrix-chart-${i}`, [], { empty: err.message });
        return 0;
      }
    })
  );
  const withPoints = results.filter((n) => n > 0).length;
  meta.textContent = [
    `${shown.length} plots · ${cols}×${maxRows > 0 ? maxRows : "∞"} grid`,
    `${withPoints} with data`,
    hidden ? `${hidden} more hidden (raise max rows)` : null,
  ]
    .filter(Boolean)
    .join(" · ");
}

function bindSeries() {
  restoreSeriesPrefs();
  document.getElementById("series-refresh").addEventListener("click", refreshSeriesView);
  document.getElementById("series-metric").addEventListener("change", () => {
    writeSeriesPrefs({ metric: document.getElementById("series-metric").value });
    refreshSeriesChart();
  });
  document.getElementById("series-window").addEventListener("change", refreshSeriesView);
  document.getElementById("series-layout").addEventListener("change", refreshSeriesView);
  document.getElementById("series-cols").addEventListener("change", refreshSeriesMatrix);
  document.getElementById("series-rows").addEventListener("change", refreshSeriesMatrix);
}

/* -------- reports -------- */

let reportsBound = false;
let reportPool = { events: [], photos: [], snippets: { events: {}, photos: {} } };
let reportUsed = new Set();

function toDatetimeLocalValue(ts) {
  if (ts == null || !Number.isFinite(Number(ts))) return "";
  const d = new Date(Number(ts) * 1000);
  const pad = (n) => String(n).padStart(2, "0");
  return `${d.getFullYear()}-${pad(d.getMonth() + 1)}-${pad(d.getDate())}T${pad(d.getHours())}:${pad(
    d.getMinutes()
  )}`;
}

function fromDatetimeLocalValue(value) {
  if (!value) return null;
  const ms = Date.parse(value);
  return Number.isFinite(ms) ? ms / 1000 : null;
}

function defaultReportWindow() {
  const end = Date.now();
  const start = end - 24 * 3600 * 1000;
  return { start: start / 1000, end: end / 1000 };
}

function bindReportsUi() {
  if (reportsBound) return;
  reportsBound = true;
  const search = document.getElementById("report-search");
  if (search) {
    let timer = null;
    search.addEventListener("input", () => {
      clearTimeout(timer);
      timer = setTimeout(() => refreshReportList(), 250);
    });
  }
  const searchGo = document.getElementById("report-search-go");
  if (searchGo) searchGo.addEventListener("click", () => refreshReportList());
  const neu = document.getElementById("report-new");
  if (neu) neu.addEventListener("click", () => resetReportEditor());
  const form = document.getElementById("report-meta-form");
  if (form) {
    form.addEventListener("submit", async (ev) => {
      ev.preventDefault();
      await saveCurrentReport();
    });
  }
  const loadPool = document.getElementById("report-load-pool");
  if (loadPool) loadPool.addEventListener("click", () => loadReportPool());
  const del = document.getElementById("report-delete");
  if (del) {
    del.addEventListener("click", async () => {
      const id = document.getElementById("report-id").value;
      if (!id) return;
      if (!confirm("Delete this report?")) return;
      const res = await fetch(`/api/reports/${encodeURIComponent(id)}`, { method: "DELETE" });
      if (!res.ok) {
        document.getElementById("report-meta-status").textContent = `HTTP ${res.status}`;
        return;
      }
      resetReportEditor();
      refreshReportList();
    });
  }
}

function resetReportEditor() {
  const win = defaultReportWindow();
  document.getElementById("report-id").value = "";
  document.getElementById("report-title").value = "";
  document.getElementById("report-start").value = toDatetimeLocalValue(win.start);
  document.getElementById("report-end").value = toDatetimeLocalValue(win.end);
  document.getElementById("report-body").value = "";
  document.getElementById("report-meta-status").textContent = "";
  document.getElementById("report-export-row").hidden = true;
  reportUsed = new Set();
  reportPool = { events: [], photos: [], snippets: { events: {}, photos: {} } };
  document.getElementById("report-pool-events").innerHTML =
    `<p class="muted">Set a timeline and load the pool.</p>`;
  document.getElementById("report-pool-photos").innerHTML =
    `<p class="muted">Tagged photos from the same window appear here.</p>`;
  document.querySelectorAll(".report-item").forEach((el) => el.classList.remove("active"));
}

async function refreshReportList() {
  const root = document.getElementById("report-list");
  if (!root) return;
  const q = (document.getElementById("report-search").value || "").trim();
  const params = new URLSearchParams({ limit: "100" });
  if (q) params.set("q", q);
  try {
    const data = await fetch(`/api/reports?${params}`).then((r) => r.json());
    const rows = data.reports || [];
    const active = document.getElementById("report-id").value;
    root.innerHTML = rows.length
      ? rows
          .map((r) => {
            const when = r.updated_ts
              ? new Date(r.updated_ts * 1000).toLocaleString()
              : "";
            return `<button type="button" class="report-item${
              active === r.id ? " active" : ""
            }" data-id="${escapeHtml(r.id)}">
              <strong>${escapeHtml(r.title || r.id)}</strong>
              <span class="muted tiny">${escapeHtml(r.window || "")}</span>
              <span class="muted tiny">${escapeHtml(when)}${
              r.summary ? ` · ${escapeHtml(r.summary)}` : ""
            }</span>
            </button>`;
          })
          .join("")
      : `<p class="muted">No reports yet.</p>`;
    root.querySelectorAll(".report-item").forEach((btn) => {
      btn.addEventListener("click", () => openReport(btn.dataset.id));
    });
  } catch (err) {
    root.innerHTML = `<p class="bad">${escapeHtml(err.message)}</p>`;
  }
}

function setReportExportLinks(id) {
  const row = document.getElementById("report-export-row");
  if (!id) {
    row.hidden = true;
    return;
  }
  row.hidden = false;
  document.getElementById("report-export-md").href = `/api/reports/${encodeURIComponent(id)}/export.md`;
  document.getElementById("report-export-pdf").href = `/api/reports/${encodeURIComponent(id)}/export.pdf`;
  document.getElementById("report-export-docx").href = `/api/reports/${encodeURIComponent(
    id
  )}/export.docx`;
}

async function openReport(id) {
  const status = document.getElementById("report-meta-status");
  try {
    const res = await fetch(`/api/reports/${encodeURIComponent(id)}`);
    const data = await res.json();
    if (!res.ok) throw new Error(data.detail || `HTTP ${res.status}`);
    const report = data.report;
    document.getElementById("report-id").value = report.id;
    document.getElementById("report-title").value = report.title || "";
    document.getElementById("report-start").value = toDatetimeLocalValue(report.start_ts);
    document.getElementById("report-end").value = toDatetimeLocalValue(report.end_ts);
    document.getElementById("report-body").value = report.body || "";
    reportUsed = new Set(((report.meta && report.meta.used_ids) || []).map(String));
    setReportExportLinks(report.id);
    if (status) status.textContent = "Loaded";
    await loadReportPool({ silent: true });
    refreshReportList();
  } catch (err) {
    if (status) status.textContent = err.message;
  }
}

async function loadReportPool({ silent = false } = {}) {
  const status = document.getElementById("report-meta-status");
  const start = fromDatetimeLocalValue(document.getElementById("report-start").value);
  const end = fromDatetimeLocalValue(document.getElementById("report-end").value);
  if (start == null || end == null) {
    if (!silent && status) status.textContent = "Set start and end times";
    return;
  }
  if (end < start) {
    if (!silent && status) status.textContent = "End must be after start";
    return;
  }
  if (!silent && status) status.textContent = "Loading pool…";
  try {
    const params = new URLSearchParams({
      start_ts: String(start),
      end_ts: String(end),
      limit: "300",
    });
    const res = await fetch(`/api/reports/pool?${params}`);
    const data = await res.json();
    if (!res.ok) throw new Error(data.detail || `HTTP ${res.status}`);
    reportPool = {
      events: data.events || [],
      photos: data.photos || [],
      snippets: data.snippets || { events: {}, photos: {} },
    };
    renderReportPool();
    if (!silent && status) {
      status.textContent = `${reportPool.events.length} event(s), ${reportPool.photos.length} image(s)`;
    }
  } catch (err) {
    if (!silent && status) status.textContent = err.message;
  }
}

function renderReportPool() {
  const eventsRoot = document.getElementById("report-pool-events");
  const photosRoot = document.getElementById("report-pool-photos");
  const events = reportPool.events || [];
  const photos = reportPool.photos || [];
  eventsRoot.innerHTML = events.length
    ? events
        .map((ev) => {
          const id = String(ev.id || "");
          return `<button type="button" class="report-pool-item${
            reportUsed.has(id) ? " used" : ""
          }" data-kind="event" data-id="${escapeHtml(id)}">
            <span class="kind">${escapeHtml(ev.kind || "event")}</span>
            <span class="muted tiny">${escapeHtml(formatEventTime(ev.ts))}</span>
            <span>${escapeHtml(ev.text || "")}</span>
          </button>`;
        })
        .join("")
    : `<p class="muted">No events in this window.</p>`;
  photosRoot.innerHTML = photos.length
    ? photos
        .map((p) => {
          const id = String(p.id);
          const tags = (p.tags || [])
            .filter((t) => !(t && t.kind === "system"))
            .map((t) => (typeof t === "string" ? t : t.tag))
            .filter(Boolean)
            .join(", ");
          return `<button type="button" class="report-photo-tile${
            reportUsed.has(`photo:${id}`) ? " used" : ""
          }" data-kind="photo" data-id="${escapeHtml(id)}">
            <img src="${escapeHtml(p.url)}" alt="" loading="lazy" />
            <span class="cap">
              <span>${escapeHtml(formatEventTime(p.captured_ts))}</span>
              <span class="muted">${escapeHtml(tags || "untagged")}</span>
            </span>
          </button>`;
        })
        .join("")
    : `<p class="muted">No photos in this window.</p>`;

  eventsRoot.querySelectorAll("[data-kind='event']").forEach((btn) => {
    btn.addEventListener("click", () => appendReportSnippet("event", btn.dataset.id));
  });
  photosRoot.querySelectorAll("[data-kind='photo']").forEach((btn) => {
    btn.addEventListener("click", () => appendReportSnippet("photo", btn.dataset.id));
  });
}

function appendReportSnippet(kind, id) {
  const body = document.getElementById("report-body");
  let key = String(id);
  let snippet = "";
  if (kind === "event") {
    snippet = (reportPool.snippets.events || {})[key] || "";
  } else {
    key = `photo:${id}`;
    snippet = (reportPool.snippets.photos || {})[String(id)] || "";
  }
  if (!snippet) return;
  if (reportUsed.has(key)) return;
  const current = body.value || "";
  const sep = current && !current.endsWith("\n\n") ? (current.endsWith("\n") ? "\n" : "\n\n") : "";
  body.value = current + sep + snippet;
  reportUsed.add(key);
  renderReportPool();
  body.focus();
  body.scrollTop = body.scrollHeight;
}

async function saveCurrentReport() {
  const status = document.getElementById("report-meta-status");
  const id = document.getElementById("report-id").value;
  const title = document.getElementById("report-title").value.trim();
  const start_ts = fromDatetimeLocalValue(document.getElementById("report-start").value);
  const end_ts = fromDatetimeLocalValue(document.getElementById("report-end").value);
  const body = document.getElementById("report-body").value;
  if (!title) {
    if (status) status.textContent = "Title required";
    return;
  }
  if (start_ts == null || end_ts == null) {
    if (status) status.textContent = "Timeline required";
    return;
  }
  const payload = {
    title,
    start_ts,
    end_ts,
    body,
    meta: { used_ids: Array.from(reportUsed) },
  };
  if (status) status.textContent = "Saving…";
  try {
    const res = await fetch(id ? `/api/reports/${encodeURIComponent(id)}` : "/api/reports", {
      method: id ? "PATCH" : "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(payload),
    });
    const data = await res.json().catch(() => ({}));
    if (!res.ok) throw new Error(data.detail || `HTTP ${res.status}`);
    const report = data.report;
    document.getElementById("report-id").value = report.id;
    document.getElementById("report-body").value = report.body || body;
    setReportExportLinks(report.id);
    if (status) status.textContent = "Saved";
    refreshReportList();
  } catch (err) {
    if (status) status.textContent = err.message;
  }
}

async function loadReportsTab() {
  bindReportsUi();
  if (!document.getElementById("report-start").value) {
    resetReportEditor();
  }
  await refreshReportList();
}

/* -------- events -------- */

let eventsBound = false;

function formatEventTime(ts) {
  if (ts == null || !Number.isFinite(Number(ts))) return "—";
  const d = new Date(Number(ts) * 1000);
  return d.toLocaleString(undefined, {
    year: "numeric",
    month: "short",
    day: "2-digit",
    hour: "2-digit",
    minute: "2-digit",
    second: "2-digit",
  });
}

function bindEventsUi() {
  if (eventsBound) return;
  eventsBound = true;
  const win = document.getElementById("events-window");
  if (win) win.addEventListener("change", () => loadEventsTab());
  const refresh = document.getElementById("events-refresh");
  if (refresh) refresh.addEventListener("click", () => loadEventsTab());
}

async function loadEventsTab() {
  bindEventsUi();
  const root = document.getElementById("events-list");
  const meta = document.getElementById("events-meta");
  if (!root) return;
  const windowSel = document.getElementById("events-window");
  const since = windowSel ? windowSel.value : "86400";
  const params = new URLSearchParams({ limit: "250" });
  if (since) params.set("since_s", since);
  try {
    const res = await fetch(`/api/events?${params}`);
    if (!res.ok) throw new Error(`HTTP ${res.status}`);
    const data = await res.json();
    const events = data.events || [];
    if (meta) meta.textContent = `${events.length} event(s)`;
    if (!events.length) {
      root.innerHTML = `<p class="muted" style="padding:0.85rem">No events in this window yet.</p>`;
      return;
    }
    root.innerHTML = events
      .map((ev) => {
        const kind = escapeHtml(ev.kind || "event");
        const text = escapeHtml(ev.text || "");
        return `<div class="events-row" role="row" data-id="${escapeHtml(ev.id || "")}">
          <span class="events-time" role="cell">${escapeHtml(formatEventTime(ev.ts))}</span>
          <span class="events-kind" role="cell">${kind}</span>
          <span class="events-text" role="cell">${text}</span>
        </div>`;
      })
      .join("");
  } catch (err) {
    if (meta) meta.textContent = "";
    root.innerHTML = `<p class="bad" style="padding:0.85rem">${escapeHtml(err.message)}</p>`;
  }
}

/* -------- photos -------- */

let photoFilterTag = "";
let selectedPhotoId = null;
let photosBound = false;

function formatPhotoTags(tags) {
  return (tags || [])
    .map((t) => (typeof t === "string" ? t : t.tag))
    .filter(Boolean)
    .join(", ");
}

function bindPhotosUi() {
  if (photosBound) return;
  photosBound = true;
  const form = document.getElementById("photo-upload-form");
  if (form) {
    form.addEventListener("submit", async (ev) => {
      ev.preventDefault();
      const status = document.getElementById("photo-upload-status");
      const fileInput = document.getElementById("photo-file");
      if (!fileInput.files || !fileInput.files[0]) {
        if (status) status.textContent = "Choose a photo";
        return;
      }
      const body = new FormData();
      body.append("file", fileInput.files[0]);
      body.append("tags", document.getElementById("photo-tags").value.trim());
      body.append("note", document.getElementById("photo-note").value.trim());
      body.append("source", "upload");
      if (status) status.textContent = "Uploading…";
      try {
        const res = await fetch("/api/photos", { method: "POST", body });
        const data = await res.json().catch(() => ({}));
        if (!res.ok) throw new Error(data.detail || `HTTP ${res.status}`);
        if (status) status.textContent = `Saved #${data.photo.id}`;
        form.reset();
        selectedPhotoId = data.photo.id;
        await loadPhotosTab({ keepSelection: true });
      } catch (err) {
        if (status) status.textContent = err.message;
      }
    });
  }
  ["photo-day-filter", "photo-source-filter"].forEach((id) => {
    const el = document.getElementById(id);
    if (el) el.addEventListener("change", () => loadPhotosTab());
  });
  const search = document.getElementById("photo-search");
  if (search) {
    let timer = null;
    search.addEventListener("input", () => {
      clearTimeout(timer);
      timer = setTimeout(() => loadPhotosTab(), 250);
    });
  }
  const refresh = document.getElementById("photo-refresh");
  if (refresh) refresh.addEventListener("click", () => loadPhotosTab());
  const save = document.getElementById("photo-detail-save");
  if (save) {
    save.addEventListener("click", async () => {
      if (!selectedPhotoId) return;
      const status = document.getElementById("photo-detail-status");
      if (status) status.textContent = "Saving…";
      try {
        const res = await fetch(`/api/photos/${selectedPhotoId}`, {
          method: "PATCH",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({
            note: document.getElementById("photo-detail-note").value,
            tags: document.getElementById("photo-detail-tags").value,
            replace_tags: true,
          }),
        });
        const data = await res.json().catch(() => ({}));
        if (!res.ok) throw new Error(data.detail || `HTTP ${res.status}`);
        if (status) status.textContent = "Saved";
        await loadPhotosTab({ keepSelection: true });
      } catch (err) {
        if (status) status.textContent = err.message;
      }
    });
  }
  const del = document.getElementById("photo-detail-delete");
  if (del) {
    del.addEventListener("click", async () => {
      if (!selectedPhotoId) return;
      if (!confirm("Delete this photo from the archive?")) return;
      const status = document.getElementById("photo-detail-status");
      try {
        const res = await fetch(`/api/photos/${selectedPhotoId}`, { method: "DELETE" });
        if (!res.ok) throw new Error(`HTTP ${res.status}`);
        selectedPhotoId = null;
        document.getElementById("photo-detail").hidden = true;
        if (status) status.textContent = "";
        await loadPhotosTab();
      } catch (err) {
        if (status) status.textContent = err.message;
      }
    });
  }
}

async function loadPhotosTab({ keepSelection = false } = {}) {
  bindPhotosUi();
  const day = document.getElementById("photo-day-filter").value;
  const source = document.getElementById("photo-source-filter").value;
  const q = document.getElementById("photo-search").value.trim();
  const params = new URLSearchParams({ limit: "120" });
  if (day) params.set("day", day);
  if (source) params.set("source", source);
  if (q) params.set("q", q);
  if (photoFilterTag) params.set("tag", photoFilterTag);
  try {
    const [listData, daysData, tagsData] = await Promise.all([
      fetch(`/api/photos?${params}`).then((r) => r.json()),
      fetch("/api/photos/days").then((r) => r.json()),
      fetch("/api/photos/tags").then((r) => r.json()),
    ]);
    const daySelect = document.getElementById("photo-day-filter");
    const currentDay = daySelect.value;
    daySelect.innerHTML =
      `<option value="">All days</option>` +
      (daysData.days || [])
        .map(
          (d) =>
            `<option value="${escapeHtml(d.day)}">${escapeHtml(d.day)} (${d.count})</option>`
        )
        .join("");
    if ([...daySelect.options].some((o) => o.value === currentDay)) daySelect.value = currentDay;

    const tagRoot = document.getElementById("photo-tag-index");
    const tags = tagsData.tags || [];
    tagRoot.innerHTML = tags.length
      ? tags
          .map((t) => {
            const active = photoFilterTag && photoFilterTag.toLowerCase() === String(t.tag).toLowerCase();
            return `<button type="button" class="photo-tag-chip${active ? " active" : ""}" data-tag="${escapeHtml(
              t.tag
            )}">${escapeHtml(t.tag)} <span class="muted">${t.count}</span></button>`;
          })
          .join("")
      : `<p class="muted">No tags yet.</p>`;
    tagRoot.querySelectorAll("[data-tag]").forEach((btn) => {
      btn.addEventListener("click", () => {
        photoFilterTag =
          photoFilterTag && photoFilterTag.toLowerCase() === btn.dataset.tag.toLowerCase()
            ? ""
            : btn.dataset.tag;
        loadPhotosTab({ keepSelection: true });
      });
    });

    const photosList = listData.photos || [];
    const grid = document.getElementById("photo-grid");
    grid.innerHTML = photosList.length
      ? photosList
          .map((p) => {
            const when = new Date(p.captured_ts * 1000).toLocaleString();
            const tagText = formatPhotoTags(p.tags);
            return `<button type="button" class="photo-tile${
              selectedPhotoId === p.id ? " active" : ""
            }" data-id="${p.id}">
              <img src="${escapeHtml(p.url)}" alt="" loading="lazy" />
              <span class="cap">
                <span>${escapeHtml(when)}</span>
                <span class="muted tiny">${escapeHtml(p.source)}${p.camera_id ? ` · ${escapeHtml(p.camera_id)}` : ""}</span>
                <span class="muted tiny">${escapeHtml(tagText || "untagged")}</span>
              </span>
            </button>`;
          })
          .join("")
      : `<p class="muted">No photos match these filters.</p>`;
    grid.querySelectorAll(".photo-tile").forEach((btn) => {
      btn.addEventListener("click", () => selectPhoto(Number(btn.dataset.id), photosList));
    });
    document.getElementById("photo-meta").textContent = `${listData.total || 0} photo(s)`;
    if (keepSelection && selectedPhotoId) {
      const match = photosList.find((p) => p.id === selectedPhotoId);
      if (match) selectPhoto(selectedPhotoId, photosList);
      else {
        selectedPhotoId = null;
        document.getElementById("photo-detail").hidden = true;
      }
    } else if (selectedPhotoId) {
      const match = photosList.find((p) => p.id === selectedPhotoId);
      if (match) selectPhoto(selectedPhotoId, photosList);
    }
  } catch (err) {
    document.getElementById("photo-grid").innerHTML = `<p class="bad">${escapeHtml(
      err.message
    )}</p>`;
  }
}

function selectPhoto(id, list) {
  selectedPhotoId = id;
  const photo = (list || []).find((p) => p.id === id);
  const detail = document.getElementById("photo-detail");
  if (!photo) {
    detail.hidden = true;
    return;
  }
  detail.hidden = false;
  document.getElementById("photo-detail-img").src = `${photo.url}?_=${Date.now()}`;
  document.getElementById("photo-detail-when").textContent = new Date(
    photo.captured_ts * 1000
  ).toLocaleString();
  document.getElementById("photo-detail-source").textContent = photo.camera_id
    ? `${photo.source} · ${photo.camera_id}`
    : photo.source;
  document.getElementById("photo-detail-path").textContent = photo.rel_path || "—";
  document.getElementById("photo-detail-tags").value = formatPhotoTags(photo.tags);
  document.getElementById("photo-detail-note").value = photo.note || "";
  document.getElementById("photo-detail-status").textContent = "";
  document.querySelectorAll(".photo-tile").forEach((el) => {
    el.classList.toggle("active", Number(el.dataset.id) === id);
  });
  if (typeof detail.scrollIntoView === "function") {
    detail.scrollIntoView({ block: "nearest", behavior: "smooth" });
  }
}

/* -------- cameras -------- */

async function loadCameras() {
  const root = document.getElementById("cameras");
  const hubRoot = document.getElementById("hub-cameras");
  try {
    const res = await fetch("/api/cameras");
    if (!res.ok) throw new Error(`HTTP ${res.status}`);
    const data = await res.json();
    const cams = data.cameras || [];
    if (!cams.length) {
      if (root) root.innerHTML = `<p class="muted">No cameras configured.</p>`;
      if (hubRoot) hubRoot.innerHTML = `<p class="muted">No cameras configured.</p>`;
      return;
    }
    if (root) {
      root.innerHTML = cams.map(renderCamera).join("");
      cams.forEach((c) => wireCamera(c));
    }
    if (hubRoot) hubRoot.innerHTML = cams.map(renderHubCamera).join("");
  } catch (err) {
    const message = `<p class="bad">Failed to load cameras: ${escapeHtml(err.message)}</p>`;
    if (root) root.innerHTML = message;
    if (hubRoot) hubRoot.innerHTML = message;
  }
}

function renderHubCamera(c) {
  const id = c.config.id;
  const device = c.opened_device || c.config.device || "—";
  return `
  <article class="cam-card hub-cam-card" data-hub-id="${escapeHtml(id)}">
    <h3>${escapeHtml(c.name || id)}
      <span class="muted"> · ${c.running ? '<span class="ok">live</span>' : '<span class="bad">stopped</span>'}</span>
    </h3>
    <img class="preview" src="/api/cameras/${id}/stream" alt="Live ${escapeHtml(id)}" />
    <div class="row"><span class="muted">Camera</span><span>${escapeHtml(id)}</span></div>
    <div class="row"><span class="muted">Device</span><span>${escapeHtml(device)}</span></div>
    <div class="row"><span class="muted">Frames</span><span>${c.frames_captured ?? 0}</span></div>
    <div class="row"><span class="muted">Status</span><span>${escapeHtml(c.last_error || (c.running ? "capturing" : "idle"))}</span></div>
  </article>`;
}

function renderHub(status) {
  const root = document.getElementById("hub-cards");
  if (!root || !status) return;
  const main = status.main || {};
  const cams = status.cameras || [];
  const live = cams.filter((c) => c.running).length;
  root.innerHTML = [
    card("Host", [
      ["Hostname", escapeHtml(main.hostname || "—")],
      ["Address", escapeHtml(main.advertise_host || "—")],
      ["API", escapeHtml(main.api || "—")],
      ["Uptime", main.uptime_s != null ? `${Math.round(main.uptime_s)}s` : "—"],
      ["Region", escapeHtml(main.region || "—")],
      ["Disk", fmtBytesGb(main.disk)],
    ]),
    card("Cameras", [
      ["Configured", String(cams.length)],
      ["Live", String(live)],
      ["Feeds", cams.map((c) => escapeHtml(c.name || c.id)).join(", ") || "—"],
    ]),
  ].join("");
}

function renderCamera(c) {
  const id = c.config.id;
  const buf = c.buffer || {};
  const illumOn = c.illuminator && c.illuminator.on;
  const device = c.opened_device || c.config.device || "—";
  return `
  <article class="cam-card" data-id="${id}">
    <h3>${escapeHtml(c.name || id)}
      <span class="muted"> · ${c.running ? '<span class="ok">live</span>' : '<span class="bad">stopped</span>'}</span>
    </h3>
    <img class="preview" src="/api/cameras/${id}/stream" alt="Live ${escapeHtml(id)}" />
    <div class="row"><span class="muted">Camera</span><span>${escapeHtml(id)}</span></div>
    <div class="row"><span class="muted">Device</span><span data-device>${escapeHtml(device)}</span></div>
    <div class="row"><span class="muted">Status</span><span data-error>${escapeHtml(c.last_error || (c.running ? "capturing" : "idle"))}</span></div>
    <div class="controls">
      <label class="ctrl">Buffer (s)
        <input type="range" min="30" max="3600" step="30" data-field="buffer_seconds" value="${c.config.buffer_seconds}" />
        <span class="val" data-val="buffer_seconds">${c.config.buffer_seconds}</span>
      </label>
      <label class="ctrl">Max disk (GB)
        <input type="range" min="0.1" max="20" step="0.1" data-field="max_gb" value="${c.config.max_gb}" />
        <span class="val" data-val="max_gb">${c.config.max_gb}</span>
      </label>
      <label class="ctrl">Capture FPS
        <input type="range" min="1" max="30" step="1" data-field="fps" value="${c.config.fps}" />
        <span class="val" data-val="fps">${c.config.fps}</span>
      </label>
      <div class="row"><span class="muted">Location</span><span data-site-location>—</span></div>
      <div class="row"><span class="muted">Ring frames</span><span data-frames>${buf.frame_count ?? 0}</span></div>
      <div class="row"><span class="muted">Ring span</span><span data-span>${buf.span_s ?? "—"}s</span></div>
      <div class="btn-row">
        <button type="button" data-action="apply">Apply buffer settings</button>
        <button type="button" data-action="archive">Archive snapshot</button>
        <button type="button" data-action="illum" class="${illumOn ? "active" : ""}">${illumOn ? "IR on" : "IR off"}</button>
        <button type="button" data-action="refresh">Refresh stats</button>
      </div>
      <p class="muted tiny" data-archive-status></p>
      <div class="scrub">
        <label class="ctrl">Explore buffer
          <input type="range" min="0" max="1000" value="1000" data-scrub disabled />
          <span class="val" data-scrub-label>—</span>
        </label>
        <img data-scrub-img alt="Buffered frame" />
      </div>
    </div>
  </article>`;
}

function wireCamera(c) {
  const id = c.config.id;
  const cardEl = document.querySelector(`.cam-card[data-id="${id}"]`);
  if (!cardEl) return;

  cardEl.querySelectorAll('input[type="range"][data-field]').forEach((input) => {
    input.addEventListener("input", () => {
      const field = input.dataset.field;
      const valEl = cardEl.querySelector(`[data-val="${field}"]`);
      if (valEl) valEl.textContent = input.value;
    });
  });

  cardEl.querySelector('[data-action="apply"]').addEventListener("click", async () => {
    const patch = {};
    cardEl.querySelectorAll("[data-field]").forEach((input) => {
      const key = input.dataset.field;
      patch[key] = key === "max_gb" ? Number(input.value) : parseInt(input.value, 10);
    });
    const res = await fetch(`/api/cameras/${id}`, {
      method: "PATCH",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(patch),
    });
    if (!res.ok) {
      alert("Failed to update camera");
      return;
    }
    await refreshCameraCard(id);
  });

  cardEl.querySelector('[data-action="illum"]').addEventListener("click", async () => {
    const btn = cardEl.querySelector('[data-action="illum"]');
    const next = !btn.classList.contains("active");
    const res = await fetch(`/api/cameras/${id}/illuminator`, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ on: next }),
    });
    if (!res.ok) return;
    const body = await res.json();
    btn.classList.toggle("active", !!body.on);
    btn.textContent = body.on ? "IR on" : "IR off";
  });

  cardEl.querySelector('[data-action="refresh"]').addEventListener("click", () => {
    refreshCameraCard(id);
  });

  cardEl.querySelector('[data-action="archive"]').addEventListener("click", async () => {
    const statusEl = cardEl.querySelector("[data-archive-status]");
    if (statusEl) statusEl.textContent = "Archiving…";
    try {
      const res = await fetch(`/api/cameras/${id}/archive-snapshot`, {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({}),
      });
      const data = await res.json().catch(() => ({}));
      if (!res.ok) throw new Error(data.detail || `HTTP ${res.status}`);
      const tags = ((data.photo && data.photo.tags) || []).map((t) => t.tag).join(", ");
      if (statusEl) {
        statusEl.textContent = tags
          ? `Saved #${data.photo.id} · ${tags}`
          : `Saved #${data.photo.id} to Photos`;
      }
    } catch (err) {
      if (statusEl) statusEl.textContent = err.message;
    }
  });

  setupScrub(id, cardEl);
}

async function refreshCameraCard(id) {
  const res = await fetch(`/api/cameras/${id}`);
  if (!res.ok) return;
  const c = await res.json();
  const cardEl = document.querySelector(`.cam-card[data-id="${id}"]`);
  if (!cardEl) return;
  cardEl.querySelector("[data-frames]").textContent = c.buffer.frame_count ?? 0;
  cardEl.querySelector("[data-span]").textContent =
    c.buffer.span_s == null ? "—" : `${c.buffer.span_s}s`;
  setupScrub(id, cardEl);
}

async function setupScrub(id, cardEl) {
  const scrub = cardEl.querySelector("[data-scrub]");
  const label = cardEl.querySelector("[data-scrub-label]");
  const img = cardEl.querySelector("[data-scrub-img]");
  const res = await fetch(`/api/cameras/${id}/buffer?limit=200`);
  if (!res.ok) return;
  const payload = await res.json();
  const frames = payload.frames || [];
  if (!frames.length) {
    scrub.disabled = true;
    label.textContent = "empty";
    img.removeAttribute("src");
    return;
  }
  scrub.disabled = false;
  scrub.min = 0;
  scrub.max = frames.length - 1;
  scrub.value = frames.length - 1;
  const show = (idx) => {
    const f = frames[idx];
    if (!f) return;
    label.textContent = new Date(f.ts * 1000).toLocaleTimeString();
    img.src = `/api/cameras/${id}/buffer/frame?ts=${f.ts}&_=${Date.now()}`;
  };
  scrub.oninput = () => show(parseInt(scrub.value, 10));
  show(frames.length - 1);
}

function objectSummary(meta) {
  if (!meta || typeof meta !== "object") return "";
  const list = Array.isArray(meta.objects) ? meta.objects : [];
  const detector = meta.detector ? String(meta.detector) : "";
  if (!list.length && !detector) return "";
  const best = new Map();
  list.forEach((obj) => {
    if (!obj || !obj.label) return;
    const conf = typeof obj.confidence === "number" ? obj.confidence : null;
    const prev = best.get(obj.label);
    if (!prev || (conf != null && (prev.conf == null || conf > prev.conf))) {
      best.set(obj.label, { conf });
    }
  });
  const names = Array.from(best.entries()).map(([label, info]) =>
    info.conf == null ? label : `${label} ${Math.round(info.conf * 100)}%`
  );
  const text = names.length ? names.join(", ") : "none identified";
  return escapeHtml(detector ? `${text} (${detector})` : text);
}

function renderEdgeEvents(events) {
  const root = document.getElementById("edge-events");
  if (!root) return;
  const sig = (events || []).map((e) => e.id).join(",");
  if (sig === root.dataset.sig) return;
  root.dataset.sig = sig;
  if (!events.length) {
    root.innerHTML = `<p class="muted">No motion windows yet.</p>`;
    return;
  }
  const groups = new Map();
  events.forEach((e) => {
    const meta = e.meta && typeof e.meta === "object" ? e.meta : {};
    const wid = meta.window_id || `single-${e.id}`;
    if (!groups.has(wid)) groups.set(wid, []);
    groups.get(wid).push(e);
  });
  root.innerHTML = Array.from(groups.values())
    .map((items) => {
      const audio = items.find((e) => e.kind === "audio" || (e.path || "").endsWith(".wav"));
      const stills = items.filter(
        (e) => e.kind === "object_still" || (e.meta && e.meta.kind === "object_still")
      );
      const frames = items.filter((e) => e !== audio && !stills.includes(e));
      frames.sort((a, b) => {
        const ai = (a.meta && a.meta.frame_index) || 0;
        const bi = (b.meta && b.meta.frame_index) || 0;
        return ai - bi;
      });
      const first = frames[0] || audio;
      if (!first) return "";
      const when = new Date(first.ts * 1000).toLocaleString();
      const pre = first.meta && first.meta.pre_s != null ? first.meta.pre_s : "—";
      const post = first.meta && first.meta.post_s != null ? first.meta.post_s : "—";
      const options = frames
        .map((f, i) => {
          const off = f.meta && f.meta.offset_s != null ? `${f.meta.offset_s}s` : `#${i + 1}`;
          return `<option value="${f.id}">${off}</option>`;
        })
        .join("");
      const player = audio
        ? `<audio controls preload="none" src="/api/edge/events/${audio.id}/audio" style="width:100%;margin-top:0.6rem"></audio>`
        : "";
      const scrub = frames.length
        ? `<div class="scrub">
          <img class="preview" data-motion-frame="${first.id}" src="/api/edge/events/${first.id}/frame" alt="motion frame" />
          <label class="ctrl" style="margin-top:0.6rem">Frame
            <select data-motion-select="${first.id}">${options}</select>
            <span class="val">${frames.length}</span>
          </label>
          ${player}
        </div>`
        : player;
      const objects = objectSummary(first.meta);
      const stillHtml = stills
        .map((still) => {
          const meta = still.meta || {};
          const box = Array.isArray(meta.objects) && meta.objects[0] ? meta.objects[0] : null;
          const name = (box && box.label) || meta.label || "object";
          const pct =
            box && typeof box.confidence === "number"
              ? ` ${Math.round(box.confidence * 100)}%`
              : "";
          return `<figure style="margin:0.6rem 0 0">
            <img class="preview" src="/api/edge/events/${still.id}/frame" alt="${escapeHtml(name)}" />
            <figcaption class="muted">${escapeHtml(name + pct)} · 16:9</figcaption>
          </figure>`;
        })
        .join("");
      return `<article class="card"><h3>${escapeHtml(first.camera_id || "edge")}</h3>
        <div class="row"><span class="muted">When</span><span>${when}</span></div>
        <div class="row"><span class="muted">Window</span><span>${pre}s before / ${post}s after</span></div>
        <div class="row"><span class="muted">Score</span><span>${first.score ?? "—"}</span></div>
        <div class="row"><span class="muted">Location</span><span>${formatLocation(
          first.meta && first.meta.location
        )}</span></div>
        ${objects ? `<div class="row"><span class="muted">Objects</span><span>${objects}</span></div>` : ""}
        ${scrub}
        ${stillHtml}
      </article>`;
    })
    .join("");
  root.querySelectorAll("[data-motion-select]").forEach((sel) => {
    sel.addEventListener("change", () => {
      const article = sel.closest("article");
      const img = article && article.querySelector("[data-motion-frame]");
      if (img) img.src = `/api/edge/events/${sel.value}/frame?_=${Date.now()}`;
    });
  });
}

/* -------- jetson / tk1 / status -------- */

function renderLora(status) {
  const cardsRoot = document.getElementById("lora-cards");
  const radioRoot = document.getElementById("lora-radio");
  if (!cardsRoot) return;
  const jetson = jetsonBody(status);
  const e5 = jetson.lora_e5;
  const sx = jetson.sx1302;
  const tel = (status && status.telemetry) || {};
  const nodes = tel.nodes || [];
  const gatewayRx = tel.gateway_rx;
  const cards = [];
  if (e5 || nodes.some((n) => (n.tags || {}).transport === "usb-uart")) {
    const usb = nodes.find((n) => (n.tags || {}).transport === "usb-uart");
    const sample = (e5 && e5.last_sample && e5.last_sample.sensors) || {};
    const tempMetric = (usb && usb.metrics && usb.metrics["node.temperature_c"]) || tel.lora_e5_temperature_c;
    const vddMetric = (usb && usb.metrics && usb.metrics["node.vdd_v"]) || tel.lora_e5_vdd_v;
    const gas = sample.mq2_mv != null;
    cards.push(
      card("USB LoRa-E5", [
        ["Node", (e5 && e5.node_id) || (usb && usb.node_id) || "e5-usb0"],
        ["Port", (e5 && e5.port) || "/dev/ttyUSB0"],
        ["Profile", escapeHtml((e5 && e5.profile) || (usb && usb.tags && usb.tags.profile) || "—")],
        ["Temperature", formatTemp(tempMetric, sample.temperature_c)],
        ["Module VDD", formatVdd(vddMetric, sample.vdd_v)],
        [
          "ADS1115",
          e5 && e5.gas_available
            ? '<span class="ok">ok</span>'
            : gas
              ? '<span class="ok">sample</span>'
              : '<span class="muted">not detected</span>',
        ],
        [
          "State",
          e5 && e5.last_error
            ? `<span class="bad">${escapeHtml(e5.last_error)}</span>`
            : e5 && e5.running
              ? '<span class="ok">polling</span>'
              : "—",
        ],
      ])
    );
  } else {
    cards.push(
      card("USB LoRa-E5", [
        ["State", '<span class="muted">no USB node reporting</span>'],
        ["Metric", "lora_e5.temperature_c"],
      ])
    );
  }
  const gateways = (status && status.gateways) || [];
  const bridge = (status && status.gateway_bridge) || {};
  const bridgeHost = bridge.host || (status && status.main && status.main.advertise_host) || window.location.hostname;
  const bridgePort = bridge.port || 1700;
  const bridgeRegion = bridge.region || (status && status.main && status.main.region) || "US915";
  const csUrl = bridge.chirpstack_url || `http://${bridgeHost}:8081`;

  if (gateways.length) {
    for (const gw of gateways) {
      const stateCls = gw.state === "online" ? "ok" : gw.state === "configured" || gw.state === "detected" ? "warn" : "bad";
      const stateLabel = gw.state === "online" ? "online" : gw.state === "configured" ? "service up (no MQTT yet)" : gw.state === "detected" ? "hardware detected" : (gw.note || "offline");
      const rows = [
        ["State", `<span class="${stateCls}">${escapeHtml(stateLabel)}</span>`],
        ["Station", gw.station_label ? escapeHtml(gw.station_label) : '<span class="muted">external / UDP :1700</span>'],
        ["Hardware", escapeHtml(gw.hardware || "—")],
      ];
      if (gw.gateway_id) rows.push(["Gateway EUI", `<code>${escapeHtml(gw.gateway_id)}</code>`]);
      if (gw.chip_version) rows.push(["Chip", escapeHtml(gw.chip_version)]);
      if (gw.server_address && gw.server_address !== bridgeHost && gw.server_address !== "127.0.0.1") {
        rows.push(["Forwarding to", `<span class="warn">${escapeHtml(gw.server_address)}</span> <span class="muted tiny">(hub is ${escapeHtml(bridgeHost)})</span>`]);
      } else if (gw.server_address) {
        rows.push(["Forwarding to", escapeHtml(gw.server_address)]);
      }
      rows.push([
        "Last RX",
        gw.last_rx_ts
          ? new Date(gw.last_rx_ts * 1000).toLocaleString()
          : gw.last_seen_ts && gw.source === "mqtt"
            ? `${new Date(gw.last_seen_ts * 1000).toLocaleString()} (stats)`
            : '<span class="muted">none yet</span>',
      ]);
      if (gw.rssi != null) rows.push(["RSSI", `${Number(gw.rssi).toFixed(0)} dBm`]);
      if (gw.rx_total != null) rows.push(["RX total", String(Math.round(gw.rx_total))]);
      rows.push(["GPS", formatLocation(gw.location)]);
      cards.push(card(gw.label || gw.gateway_id || "LoRa gateway", rows));
    }
  } else {
    cards.push(
      card("LoRa gateways", [
        ["State", '<span class="muted">none detected yet</span>'],
        ["Last RX", gatewayRx ? new Date(gatewayRx.ts * 1000).toLocaleString() : '<span class="muted">none yet</span>'],
      ])
    );
  }
  cards.push(
    card("Add a gateway", [
      ["UDP server", `<code>${escapeHtml(bridgeHost)}:${escapeHtml(String(bridgePort))}</code>`],
      ["Region", escapeHtml(String(bridgeRegion).toUpperCase())],
      ["ChirpStack", `<a href="${escapeHtml(csUrl)}" target="_blank" rel="noopener">${escapeHtml(csUrl)}</a>`],
      ["How", '<span class="muted tiny">Point any Semtech UDP forwarder or Concentratord at this host:port and register its EUI in ChirpStack. Stations running the agent report LoRa HATs and forwarders automatically.</span>'],
    ])
  );
  cardsRoot.innerHTML = cards.join("");

  if (radioRoot) {
    const radioCards = nodes
      .filter((n) => (n.tags || {}).transport === "lorawan")
      .map((n) =>
        card(`Node ${escapeHtml(n.node_id)}`, [
          ["DevEUI", escapeHtml((n.tags && n.tags.dev_eui) || "—")],
          ["Temperature", formatTemp(n.metrics["node.temperature_c"], null)],
          ["Module VDD", formatVdd(n.metrics["node.vdd_v"], null)],
          [
            "Last uplink",
            n.metrics["node.uplink"]
              ? new Date(n.metrics["node.uplink"].ts * 1000).toLocaleString()
              : "—",
          ],
        ])
      );
    if (!radioCards.length) {
      radioCards.push(
        card("LoRaWAN field nodes", [
          ["Status", '<span class="muted">waiting for radio join / uplink</span>'],
          ["Payload", "gas_ads1115_v1 / temp_v1"],
          ["Path", "ChirpStack → hub ingest → node.* metrics"],
        ])
      );
    }
    radioRoot.innerHTML = radioCards.join("");
  }
}

function loadLoraTab() {
  if (cachedStatus) renderLora(cachedStatus);
  fetchSeries("lora_e5.temperature_c", 86400)
    .then((points) =>
      drawSeries("lora-temp-chart", points, {
        color: "#e6c07b",
        empty: "No LoRa-E5 temperature samples yet",
        labelLatest: (v) => `${v.toFixed(1)} °C`,
      })
    )
    .catch((err) => drawSeries("lora-temp-chart", [], { empty: err.message }));
  fetchSeries("lora_e5.vdd_v", 86400)
    .then((points) =>
      drawSeries("lora-vdd-chart", points, {
        color: "#7aa2ce",
        empty: "No LoRa-E5 VDD samples yet",
        labelLatest: (v) => `${v.toFixed(2)} V`,
      })
    )
    .catch((err) => drawSeries("lora-vdd-chart", [], { empty: err.message }));
}

function ensureStationUi(stations) {
  const tabSlot = document.getElementById("station-tab-slot");
  const panels = document.getElementById("station-panels");
  if (!tabSlot || !panels) return;
  const sig = stations
    .map((s) =>
      [
        s.id,
        s.label || "",
        s.description || "",
        s.platform || "",
        s.agent || "",
        (s.capabilities || []).join("|"),
      ].join("~")
    )
    .join(";;");
  if (stationUiReady && tabSlot.dataset.sig === sig) return;
  const activeTab = document.querySelector(".tab.active");
  const activeId = activeTab && activeTab.dataset.tab;
  const wasInStationSlot = activeTab && activeTab.closest("#station-tab-slot");
  tabSlot.dataset.sig = sig;
  tabSlot.innerHTML = stations
    .map(
      (s) =>
        `<button type="button" class="tab${s.id === activeId ? " active" : ""}" data-tab="${escapeHtml(
          s.id
        )}" role="tab" aria-selected="${s.id === activeId ? "true" : "false"}">${escapeHtml(
          s.label || s.id
        )}</button>`
    )
    .join("");
  panels.innerHTML = stations
    .map((s) => {
      const caps = new Set(s.capabilities || []);
      const discover =
        caps.has("discover")
          ? `<div class="btn-row" style="margin-bottom:1rem">
              <button type="button" class="station-discover" data-station="${escapeHtml(s.id)}">Search for device</button>
              <span class="muted" data-discover-status="${escapeHtml(s.id)}"></span>
            </div>`
          : "";
      const charts = [];
      if (caps.has("voltage") || (s.metrics && s.metrics.voltage_in)) {
        charts.push(`<div class="scrub"><canvas class="station-chart" id="${escapeHtml(
          s.id
        )}-voltage-chart" width="1100" height="200" aria-label="${escapeHtml(s.label)} voltage"></canvas></div>`);
      }
      if (caps.has("supply_current") || (s.metrics && s.metrics.supply_current_a)) {
        charts.push(`<div class="scrub"><canvas class="station-chart" id="${escapeHtml(
          s.id
        )}-current-chart" width="1100" height="180" aria-label="${escapeHtml(s.label)} current"></canvas></div>`);
      }
      charts.push(`<div class="chart-caption">
          <p class="muted">Board ambient vs CPU on ${escapeHtml(s.platform_label || s.platform || "device")}.</p>
          <p class="chart-legend"><span class="swatch ambient"></span> Board <span class="swatch cpu"></span> CPU</p>
        </div>
        <div class="scrub"><canvas class="station-chart" id="${escapeHtml(
          s.id
        )}-tboard-chart" width="1100" height="180" aria-label="${escapeHtml(s.label)} temperature"></canvas></div>`);
      const isActive = s.id === activeId;
      return `<section id="tab-${escapeHtml(s.id)}" class="tab-panel${isActive ? " active" : ""}" role="tabpanel"${isActive ? "" : " hidden"}>
        <div class="panel-head station-panel-head">
          <div>
            <h2>${escapeHtml(s.label || s.id)}</h2>
            <p class="muted">${escapeHtml(s.description || s.platform_label || "Field station")}</p>
          </div>
          <button type="button" class="ghost station-edit-btn" data-station="${escapeHtml(s.id)}">Edit station</button>
        </div>
        ${discover}
        <div id="${escapeHtml(s.id)}-cards" class="cards"><p class="loading">Loading…</p></div>
        <div class="station-charts">${charts.join("")}</div>
      </section>`;
    })
    .join("");
  stationUiReady = true;
  panels.querySelectorAll(".station-edit-btn").forEach((btn) => {
    btn.addEventListener("click", () => openStationEditor(btn.dataset.station));
  });
  panels.querySelectorAll(".station-discover").forEach((btn) => {
    btn.addEventListener("click", async () => {
      const statusEl = panels.querySelector(`[data-discover-status="${btn.dataset.station}"]`);
      btn.disabled = true;
      if (statusEl) statusEl.textContent = "Searching…";
      try {
        const res = await fetch("/api/jetson/discover", { method: "POST" });
        const data = await res.json();
        if (!res.ok) throw new Error(data.detail || `HTTP ${res.status}`);
        if (statusEl) statusEl.textContent = data.note || data.url || "done";
        loadStatus();
      } catch (err) {
        if (statusEl) statusEl.textContent = err.message;
      } finally {
        btn.disabled = false;
      }
    });
  });
  if (wasInStationSlot && !stations.some((s) => s.id === activeId)) {
    activateTab("config");
  }
}

function renderStationPanel(stationId, status) {
  const station = (status.stations || []).find((s) => s.id === stationId);
  if (!station) return;
  const root = document.getElementById(`${station.id}-cards`);
  if (!root) return;
  const health = station.health || {};
  const caps = new Set(station.capabilities || []);
  const thr =
    (status.telemetry && status.telemetry.alert_config && status.telemetry.alert_config.voltage_min_v) ||
    "4.60";
  const cards = [
    card("Reachability", [
      ["State", badge(!!station.ok)],
      ["Platform", escapeHtml(station.platform_label || station.platform || "—")],
      ["Role", escapeHtml(station.role || "—")],
      ["Hostname", escapeHtml(health.hostname || "—")],
      ["Uptime", health.uptime_s != null ? `${Math.round(health.uptime_s)}s` : "—"],
      ["URL", escapeHtml(health.url || health.main_url || "—")],
      ...(health.ssh ? [["SSH", escapeHtml(health.ssh)]] : []),
      ...(health.discovery ? [["Discovery", escapeHtml(health.discovery.note || "—")]] : []),
      ...(health.mem && health.mem.used_pct != null
        ? [["Memory", `${health.mem.used_pct}% of ${health.mem.total_mb} MB`]]
        : []),
      ...(Array.isArray(health.load_avg) && health.load_avg.length
        ? [["Load", escapeHtml(health.load_avg.join(", "))]]
        : []),
      ["Disk", fmtBytesGb(health.disk)],
      [
        "Hub",
        escapeHtml((health.hub && health.hub.note) || health.error || "—"),
      ],
    ]),
  ];
  const loc = station.location;
  const latVal = loc && loc.latitude != null ? Number(loc.latitude).toFixed(6) : "";
  const lonVal = loc && loc.longitude != null ? Number(loc.longitude).toFixed(6) : "";
  cards.push(
    card("GPS tag", [
      ["Map", station.map_visible ? '<span class="ok">on map</span>' : '<span class="muted">no fix yet</span>'],
      ["Coordinates", formatLocation(loc)],
      ["Source", escapeHtml((loc && (loc.source || loc.fix_source)) || station.location_mode || "—")],
      ["Mode", escapeHtml(station.location_mode || "fixed")],
      [
        "Tag",
        `<div class="station-gps-form" data-station="${escapeHtml(station.id)}">
          <label>Lat <input type="number" step="any" class="station-gps-lat" value="${escapeHtml(latVal)}" /></label>
          <label>Lon <input type="number" step="any" class="station-gps-lon" value="${escapeHtml(lonVal)}" /></label>
          <div class="btn-row">
            <button type="button" class="station-gps-save">Save GPS</button>
            <button type="button" class="ghost station-gps-from-gateway">Use gateway GPS</button>
          </div>
          <span class="muted tiny station-gps-status"></span>
        </div>`,
      ],
    ])
  );
  const metricsPreview = station.metrics || {};
  const latestPreview = station.latest || {};
  if (caps.has("voltage") || metricsPreview.voltage_in) {
    const latest = latestPreview.voltage_in;
    const volt = health.voltage || {};
    cards.push(
      card("Power", [
        [
          "Input",
          latest
            ? `${latest.value.toFixed(3)} V`
            : volt.voltage_in_v != null
              ? `${volt.voltage_in_v} V`
              : "—",
        ],
        ["Threshold", `${Number(thr).toFixed(2)} V`],
        [
          "State",
          latest
            ? latest.value < Number(thr)
              ? '<span class="bad">low</span>'
              : '<span class="ok">ok</span>'
            : "—",
        ],
      ])
    );
  }
  if (caps.has("supply_current") || metricsPreview.supply_current_a) {
    const current = latestPreview.supply_current_a;
    const voltage = latestPreview.supply_voltage_v;
    const watts = latestPreview.supply_power_w;
    const supply = health.supply || {};
    cards.push(
      card("Supply", [
        ["Current", current ? `${(current.value * 1000).toFixed(0)} mA` : "waiting…"],
        ["Voltage", voltage ? `${voltage.value.toFixed(2)} V` : "—"],
        ["Power", watts ? `${watts.value.toFixed(2)} W` : "—"],
        [
          "Sensor",
          supply.ok === false
            ? `<span class="bad">${escapeHtml(supply.error || "missing")}</span>`
            : supply.ok
              ? '<span class="ok">ok</span>'
              : "—",
        ],
      ])
    );
  }
  const temps = stationLatestTemp(station);
  const therm = health.thermal || {};
  cards.push(
    card("Temperature", [
      ["Board", fmtAmbient(temps.board) !== "—" ? fmtAmbient(temps.board) : therm.tboard_c != null ? fmtAmbient(Number(therm.tboard_c)) : "waiting…"],
      ["CPU", fmtAmbient(temps.cpu) !== "—" ? fmtAmbient(temps.cpu) : therm.tcpu_c != null ? fmtAmbient(Number(therm.tcpu_c)) : "—"],
      ["Seen", temps.seen ? new Date(temps.seen * 1000).toLocaleTimeString() : "—"],
    ])
  );
  const motion = health.motion_camera || {};
  if (motion && (motion.device || motion.running != null)) {
    cards.push(
      card("Motion camera", [
        ["Running", motion.running ? '<span class="ok">yes</span>' : '<span class="bad">no</span>'],
        ["Device", escapeHtml(motion.device_open || motion.device || "—")],
        ["Triggers", motion.triggers != null ? String(motion.triggers) : "—"],
      ])
    );
  }
  const devs = health.devices;
  if (devs || station.agent === "generic") {
    const fmtList = (arr, fn) => {
      if (!Array.isArray(arr) || !arr.length) return '<span class="muted">none</span>';
      return `<ul class="device-list">${arr.map((it) => `<li>${fn(it)}</li>`).join("")}</ul>`;
    };
    if (devs) {
      cards.push(
        card("Devices", [
          ["Cameras", fmtList(devs.cameras, (c) => `<code>${escapeHtml(c.path || "")}</code> ${escapeHtml(c.name || "")}`)],
          ["Serial", fmtList(devs.serial, (s) => `<code>${escapeHtml(s.path || "")}</code>${s.by_id ? ` <span class="muted tiny">${escapeHtml(s.by_id)}</span>` : ""}`)],
          ["I2C", fmtList(devs.i2c, (b) => `<code>${escapeHtml(b.path || "")}</code> ${escapeHtml(b.name || "")}`)],
          ["GPS", fmtList(devs.gps, (g) => `<code>${escapeHtml(g.path || "")}</code>${g.name ? ` ${escapeHtml(g.name)}` : ""}`)],
          ...(() => {
            const lora = devs.lora;
            if (!lora) return [];
            const items = [];
            if (lora.gateway_id) items.push(`EUI <code>${escapeHtml(lora.gateway_id)}</code>`);
            for (const s of (lora.services || [])) {
              items.push(`<code>${escapeHtml(s.name)}</code> (${escapeHtml(s.state || "unknown")})`);
            }
            for (const m of (lora.modules || [])) {
              items.push(escapeHtml(m.name || m.path || m.vid_pid || "module"));
            }
            if (!items.length && Array.isArray(lora.spidev) && lora.spidev.length) {
              items.push(`<span class="muted">SPI buses: ${lora.spidev.map((p) => `<code>${escapeHtml(p)}</code>`).join(", ")}</span>`);
            }
            return items.length ? [["LoRa", `<ul class="device-list">${items.map((x) => `<li>${x}</li>`).join("")}</ul>`]] : [];
          })(),
          ["USB", fmtList(devs.usb, (u) => `${escapeHtml(u.name || u.vid_pid || "")} <span class="muted tiny">${escapeHtml(u.vid_pid || "")}</span>`)],
          ["Scanned", devs.ts ? new Date(devs.ts * 1000).toLocaleTimeString() : "—"],
        ])
      );
    } else {
      cards.push(
        card("Devices", [
          ["Status", '<span class="muted">waiting for agent scan…</span>'],
        ])
      );
    }
  }
  root.innerHTML = cards.join("");
  bindStationGpsForm(root, station);

  const metrics = station.metrics || {};
  if (metrics.voltage_in) {
    fetchSeries(metrics.voltage_in)
      .then((points) =>
        drawSeries(`${station.id}-voltage-chart`, points, {
          threshold: Number(thr),
          color: "#c4a35a",
          empty: "No voltage samples yet",
        })
      )
      .catch(() => drawSeries(`${station.id}-voltage-chart`, []));
  }
  if (metrics.supply_current_a) {
    fetchSeries(metrics.supply_current_a)
      .then((points) =>
        drawSeries(`${station.id}-current-chart`, points, {
          scale: (v) => v * 1000,
          color: "#7dcea0",
          empty: "No current samples yet",
          labelLatest: (v) => `${v.toFixed(0)} mA`,
        })
      )
      .catch(() => drawSeries(`${station.id}-current-chart`, []));
  }
  if (metrics.tboard_c) {
    Promise.all([
      fetchSeries(metrics.tboard_c),
      metrics.tcpu_c ? fetchSeries(metrics.tcpu_c) : Promise.resolve([]),
    ])
      .then(([board, cpu]) =>
        drawSeries(`${station.id}-tboard-chart`, board, {
          empty: "No board-temp samples yet",
          series: [
            { points: board, color: "#e6c07b" },
            { points: cpu, color: "#7aa2ce" },
          ],
          labelLatest: (v, all) => {
            const cpuLatest = all && all[1] ? all[1][all[1].length - 1] : null;
            return `Board ${v.toFixed(1)} °C` + (cpuLatest != null ? ` · CPU ${cpuLatest.toFixed(1)} °C` : "");
          },
        })
      )
      .catch(() => drawSeries(`${station.id}-tboard-chart`, []));
  }
}

function renderStations(status) {
  const stations = status.stations || [];
  cachedStations = stations;
  ensureStationUi(stations);
  const active = document.querySelector(".tab.active");
  const activeId = active && active.dataset.tab;
  if (activeId && isStationTabId(activeId)) {
    renderStationPanel(activeId, status);
  }
  renderStationList(stations);
  renderStationMarkers(stations);
  renderStationManageList(stations);
}

function renderStationManageList(stations) {
  const root = document.getElementById("station-manage-list");
  if (!root) return;
  const rows = stations || [];
  if (!rows.length) {
    root.innerHTML = `<p class="muted">No stations configured. Use the form to add one.</p>`;
    return;
  }
  root.innerHTML = rows
    .map((s) => {
      const locText = s.map_visible ? formatLocation(s.location) : "untagged";
      const tokenNote = s.agent === "generic" ? (s.has_token ? "token set" : "no token") : "n/a";
      return `<article class="card">
        <div class="switch-card-head">
          <h3>${MARKER_ICON.station} ${escapeHtml(s.label || s.id)}</h3>
          ${badge(!!s.ok)}
        </div>
        <div class="row"><span class="muted">ID</span><span><code>${escapeHtml(s.id)}</code></span></div>
        <div class="row"><span class="muted">Platform</span><span>${escapeHtml(s.platform_label || s.platform)}</span></div>
        <div class="row"><span class="muted">Agent</span><span>${escapeHtml(s.agent || "generic")}</span></div>
        <div class="row"><span class="muted">Auth</span><span>${escapeHtml(tokenNote)}</span></div>
        <div class="row"><span class="muted">Location</span><span>${locText}</span></div>
        ${s.description ? `<p class="muted tiny" style="margin:0.4rem 0 0">${escapeHtml(s.description)}</p>` : ""}
        <div class="btn-row" style="margin-top:0.7rem">
          <button type="button" class="ghost sm-open" data-station="${escapeHtml(s.id)}">Open tab</button>
          <button type="button" class="ghost sm-edit" data-station="${escapeHtml(s.id)}">Edit</button>
        </div>
      </article>`;
    })
    .join("");
  root.querySelectorAll(".sm-open").forEach((btn) => {
    btn.addEventListener("click", () => activateTab(btn.dataset.station));
  });
  root.querySelectorAll(".sm-edit").forEach((btn) => {
    btn.addEventListener("click", () => openStationEditor(btn.dataset.station));
  });
}

function clearStationManageForm({ hideSetup = true } = {}) {
  const form = document.getElementById("station-manage-form");
  if (form) form.reset();
  document.getElementById("sm-form-title").textContent = "Add station";
  document.getElementById("sm-editing-id").value = "";
  const idInput = document.getElementById("sm-id");
  if (idInput) {
    idInput.value = "";
    idInput.readOnly = false;
  }
  document.getElementById("sm-role").value = "edge";
  document.getElementById("sm-edit-actions").hidden = true;
  document.getElementById("sm-status").textContent = "";
  if (hideSetup) {
    document.getElementById("station-setup-box").hidden = true;
    activeSetupStationId = null;
    activeSetupToken = null;
  }
}

let activeSetupStationId = null;
let activeSetupToken = null;

function showStationSetupBox(stationId, { setupCommand = "", installCommand = "", token = "", ip = "" } = {}) {
  const box = document.getElementById("station-setup-box");
  const cmdsWrap = document.getElementById("station-commands-wrap");
  const installPre = document.getElementById("station-install-cmd");
  const setupPre = document.getElementById("station-setup-cmd");
  const targetInput = document.getElementById("sp-target");
  const pwInput = document.getElementById("sp-password");
  const hint = document.getElementById("sp-hint");
  const status = document.getElementById("sp-status");
  const out = document.getElementById("sp-output");
  if (!box) return;
  activeSetupStationId = stationId;
  activeSetupToken = token || null;
  if (targetInput && ip && !targetInput.value.trim()) {
    targetInput.value = `pi@${ip}`;
  }
  if (pwInput) pwInput.value = "";
  if (status) status.textContent = "";
  if (out) {
    out.textContent = "";
    out.hidden = true;
  }
  const hasCmds = !!(setupCommand || installCommand);
  if (cmdsWrap) cmdsWrap.hidden = !hasCmds;
  if (installPre) installPre.textContent = installCommand || "";
  if (setupPre) setupPre.textContent = setupCommand || "";
  if (hint) {
    hint.textContent = token
      ? "Uses this station's newly generated token. Password is used once for ssh-copy-id and never stored. Remote user needs passwordless sudo."
      : "Re-provisioning without a visible token automatically rotates the station token. Password is used once for ssh-copy-id and never stored.";
  }
  box.hidden = false;
}

function openStationEditor(stationId) {
  activateTab("config");
  const sw = (cachedStations || []).find((s) => s.id === stationId);
  if (sw) {
    document.getElementById("sm-form-title").textContent = `Edit ${sw.label || sw.id}`;
    document.getElementById("sm-editing-id").value = sw.id;
    const idInput = document.getElementById("sm-id");
    idInput.value = sw.id;
    idInput.readOnly = true;
    document.getElementById("sm-label").value = sw.label || "";
    document.getElementById("sm-platform").value = sw.platform || "generic";
    document.getElementById("sm-agent").value = sw.agent || "generic";
    document.getElementById("sm-role").value = sw.role || "edge";
    document.getElementById("sm-loc-mode").value = sw.location_mode || "fixed";
    const loc = sw.location || sw;
    document.getElementById("sm-lat").value = loc && loc.latitude != null ? String(loc.latitude) : "";
    document.getElementById("sm-lon").value = loc && loc.longitude != null ? String(loc.longitude) : "";
    document.getElementById("sm-desc").value = sw.description || "";
    document.getElementById("sm-edit-actions").hidden = false;
    document.getElementById("sm-status").textContent = "";
    const targetInput = document.getElementById("sp-target");
    if (targetInput) targetInput.value = (sw.health && sw.health.ssh) || "";
    if (sw.agent === "generic") {
      showStationSetupBox(sw.id, { ip: (sw.health && sw.health.ip) || "" });
    } else {
      document.getElementById("station-setup-box").hidden = true;
      activeSetupStationId = null;
      activeSetupToken = null;
    }
  } else {
    clearStationManageForm();
  }
  const anchor = document.getElementById("config-stations");
  if (anchor) anchor.scrollIntoView({ behavior: "smooth", block: "start" });
}

function bindStationManageUi() {
  const addBtn = document.getElementById("tab-add-station");
  if (addBtn) {
    addBtn.addEventListener("click", (ev) => {
      ev.stopPropagation();
      openStationEditor(null);
      const labelEl = document.getElementById("sm-label");
      if (labelEl) labelEl.focus();
    });
  }
  const form = document.getElementById("station-manage-form");
  if (!form) return;

  form.addEventListener("submit", async (ev) => {
    ev.preventDefault();
    const status = document.getElementById("sm-status");
    const editingId = document.getElementById("sm-editing-id").value.trim();
    const latRaw = document.getElementById("sm-lat").value.trim();
    const lonRaw = document.getElementById("sm-lon").value.trim();
    if ((latRaw === "") !== (lonRaw === "")) {
      status.textContent = "Enter both latitude and longitude, or leave both blank.";
      return;
    }
    const payload = {
      label: document.getElementById("sm-label").value.trim(),
      platform: document.getElementById("sm-platform").value,
      agent: document.getElementById("sm-agent").value,
      role: document.getElementById("sm-role").value.trim() || "edge",
      location_mode: document.getElementById("sm-loc-mode").value,
      description: document.getElementById("sm-desc").value,
    };
    if (!editingId) {
      const rawId = document.getElementById("sm-id").value.trim();
      if (rawId) payload.id = rawId;
    }
    if (latRaw !== "" && lonRaw !== "") {
      payload.latitude = Number(latRaw);
      payload.longitude = Number(lonRaw);
    } else if (editingId) {
      payload.clear_location = true;
    }
    status.textContent = "Saving…";
    try {
      const url = editingId ? `/api/stations/${encodeURIComponent(editingId)}` : "/api/stations";
      const res = await fetch(url, {
        method: editingId ? "PATCH" : "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify(payload),
      });
      const data = await res.json().catch(() => ({}));
      if (!res.ok) throw new Error(data.detail || `HTTP ${res.status}`);
      const hasSetup = !!(data.setup_command && data.station);
      clearStationManageForm({ hideSetup: !hasSetup });
      if (hasSetup) {
        const targetInput = document.getElementById("sp-target");
        if (targetInput) targetInput.value = "";
        showStationSetupBox(data.station.id, {
          setupCommand: data.setup_command,
          installCommand: data.install_command,
          token: data.token,
        });
      }
      status.textContent = editingId ? "Updated" : "Created";
      await loadStatus();
    } catch (err) {
      status.textContent = err.message;
    }
  });

  document.getElementById("sm-clear").addEventListener("click", () => clearStationManageForm());
  document.getElementById("sm-use-gps").addEventListener("click", async () => {
    const status = document.getElementById("sm-status");
    const data = await fetch("/api/locations?since_s=2592000&limit=10").then((r) => r.json());
    const loc = data.latest;
    if (!loc || !validLatLng(loc)) {
      status.textContent = "No GPS fix available";
      return;
    }
    document.getElementById("sm-lat").value = Number(loc.latitude).toFixed(6);
    document.getElementById("sm-lon").value = Number(loc.longitude).toFixed(6);
    status.textContent = "Filled from latest GPS";
  });
  document.getElementById("sm-rotate-token").addEventListener("click", async () => {
    const id = document.getElementById("sm-editing-id").value.trim();
    if (!id) return;
    if (!confirm(`Generate a new token for ${id}? The previous token will stop working.`)) return;
    const status = document.getElementById("sm-status");
    try {
      const res = await fetch(`/api/stations/${encodeURIComponent(id)}/token`, { method: "POST" });
      const data = await res.json().catch(() => ({}));
      if (!res.ok) throw new Error(data.detail || `HTTP ${res.status}`);
      showStationSetupBox(id, {
        setupCommand: data.setup_command,
        installCommand: data.install_command,
        token: data.token,
      });
      status.textContent = "Token rotated";
      loadStatus();
    } catch (err) {
      status.textContent = err.message;
    }
  });
  document.getElementById("sm-delete").addEventListener("click", async () => {
    const id = document.getElementById("sm-editing-id").value.trim();
    if (!id) return;
    if (!confirm(`Delete station "${id}"? Historical telemetry points will remain in the database.`)) return;
    const res = await fetch(`/api/stations/${encodeURIComponent(id)}`, { method: "DELETE" });
    if (res.ok) {
      clearStationManageForm();
      await loadStatus();
    }
  });
  const copyText = async (elId, label) => {
    const cmd = (document.getElementById(elId)?.textContent) || "";
    const status = document.getElementById("sm-status");
    try {
      await navigator.clipboard.writeText(cmd);
      status.textContent = label;
    } catch (_err) {
      status.textContent = "Select and copy the command manually";
    }
  };
  document.getElementById("station-setup-copy")?.addEventListener("click", () =>
    copyText("station-setup-cmd", "Copied test command")
  );
  document.getElementById("station-install-copy")?.addEventListener("click", () =>
    copyText("station-install-cmd", "Copied install command")
  );
  document.getElementById("sp-run")?.addEventListener("click", async () => {
    const sid = activeSetupStationId || document.getElementById("sm-editing-id").value.trim();
    const target = document.getElementById("sp-target").value.trim();
    const pwEl = document.getElementById("sp-password");
    const password = pwEl.value;
    const copyKey = document.getElementById("sp-copy-key").checked;
    const status = document.getElementById("sp-status");
    const out = document.getElementById("sp-output");
    const btn = document.getElementById("sp-run");
    if (!sid) {
      status.textContent = "Save or select a station first.";
      return;
    }
    if (!target) {
      status.textContent = "Enter an SSH target (e.g. pi@192.168.1.42).";
      return;
    }
    btn.disabled = true;
    status.textContent = "Provisioning over SSH…";
    out.hidden = true;
    out.textContent = "";
    try {
      const payload = { target, copy_ssh_key: copyKey };
      if (password) payload.password = password;
      if (activeSetupToken) payload.token = activeSetupToken;
      pwEl.value = "";
      const res = await fetch(`/api/stations/${encodeURIComponent(sid)}/provision`, {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify(payload),
      });
      const data = await res.json().catch(() => ({}));
      if (!res.ok) throw new Error(data.detail || `HTTP ${res.status}`);
      if (data.token_rotated && data.token) {
        showStationSetupBox(sid, {
          setupCommand: data.setup_command,
          installCommand: data.install_command,
          token: data.token,
        });
      }
      const notes = ["Provisioned successfully."];
      if (data.ssh_key_installed) notes.push("SSH key installed.");
      if (data.token_rotated) notes.push("Token rotated.");
      status.textContent = notes.join(" ");
      if (data.output) {
        out.textContent = data.output;
        out.hidden = false;
      }
      await loadStatus();
    } catch (err) {
      status.textContent = "Provisioning failed.";
      out.textContent = err.message || String(err);
      out.hidden = false;
    } finally {
      btn.disabled = false;
    }
  });
}

async function saveStationGps(stationId, payload) {
  const res = await fetch(`/api/stations/${encodeURIComponent(stationId)}/location`, {
    method: "PATCH",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(payload),
  });
  const data = await res.json().catch(() => ({}));
  if (!res.ok) throw new Error(data.detail || `HTTP ${res.status}`);
  return data;
}

function bindStationGpsForm(root, station) {
  const form = root.querySelector(`.station-gps-form[data-station="${station.id}"]`);
  if (!form) return;
  const statusEl = form.querySelector(".station-gps-status");
  const latInput = form.querySelector(".station-gps-lat");
  const lonInput = form.querySelector(".station-gps-lon");
  const saveBtn = form.querySelector(".station-gps-save");
  if (saveBtn) {
    saveBtn.addEventListener("click", async () => {
      const latitude = Number(latInput.value);
      const longitude = Number(lonInput.value);
      if (!Number.isFinite(latitude) || !Number.isFinite(longitude)) {
        if (statusEl) statusEl.textContent = "Enter valid latitude / longitude";
        return;
      }
      if (statusEl) statusEl.textContent = "Saving…";
      try {
        await saveStationGps(station.id, {
          latitude,
          longitude,
          location_mode: "fixed",
        });
        if (statusEl) statusEl.textContent = "Saved";
        loadStatus();
      } catch (err) {
        if (statusEl) statusEl.textContent = err.message;
      }
    });
  }
  const fromGw = form.querySelector(".station-gps-from-gateway");
  if (fromGw) {
    fromGw.addEventListener("click", async () => {
      if (statusEl) statusEl.textContent = "Saving…";
      try {
        const loc = cachedStatus && cachedStatus.telemetry && cachedStatus.telemetry.location;
        if (!validLatLng(loc)) throw new Error("No gateway GPS fix yet");
        latInput.value = Number(loc.latitude).toFixed(6);
        lonInput.value = Number(loc.longitude).toFixed(6);
        await saveStationGps(station.id, {
          latitude: Number(loc.latitude),
          longitude: Number(loc.longitude),
          altitude_m: loc.altitude_m != null ? Number(loc.altitude_m) : undefined,
          location_mode: station.role === "gateway" ? "gateway_gps" : "fixed",
        });
        if (statusEl) statusEl.textContent = "Tagged from gateway GPS";
        loadStatus();
      } catch (err) {
        if (statusEl) statusEl.textContent = err.message;
      }
    });
  }
}

function renderStationList(stations) {
  const list = document.getElementById("station-list");
  if (!list) return;
  const rows = stations || [];
  list.innerHTML = rows.length
    ? rows
        .map((s) => {
          const glyph = MARKER_ICON[s.marker_type] || MARKER_ICON.station;
          const ll = formatLocation(s.location);
          return `<button type="button" class="feature-item station-list-item" data-station="${escapeHtml(
            s.id
          )}">
            <span><span class="marker-chip">${glyph}</span>${escapeHtml(s.label || s.id)}</span>
            <span class="muted">${s.map_visible ? ll : "no GPS"}</span>
          </button>`;
        })
        .join("")
    : `<p class="muted">No stations configured.</p>`;
  list.querySelectorAll(".station-list-item").forEach((btn) => {
    btn.addEventListener("click", () => {
      const station = (cachedStations || []).find((s) => s.id === btn.dataset.station);
      if (!station) return;
      const ll = validLatLng(station.location);
      if (mapReady && ll) {
        map.panTo(ll);
        const marker = stationMarkers.get(station.id);
        if (marker) marker.openPopup();
      }
    });
  });
}

function renderStationMarkers(stations) {
  if (!mapReady || !stationLayer) return;
  stationLayer.clearLayers();
  stationMarkers.clear();
  (stations || []).forEach((station) => {
    const ll = validLatLng(station.location);
    if (!ll) return;
    const marker = L.marker(ll, {
      icon: featureDivIcon(station.marker_type || "station"),
      draggable: station.location_mode !== "gateway_gps",
      title: station.label || station.id,
    });
    const temps = stationLatestTemp(station);
    marker.bindPopup(
      `<strong>${escapeHtml(station.label || station.id)}</strong><br/>` +
        `${escapeHtml(station.platform_label || station.platform || "")}<br/>` +
        `${formatLocation(station.location)}` +
        (temps.board != null ? `<br/>Board ${temps.board.toFixed(1)} °C` : "")
    );
    marker.on("dragend", async () => {
      const next = marker.getLatLng();
      try {
        await saveStationGps(station.id, {
          latitude: next.lat,
          longitude: next.lng,
          location_mode: "fixed",
        });
        loadStatus();
      } catch (err) {
        marker.setLatLng(ll);
        console.warn("station GPS save failed", err);
      }
    });
    marker.addTo(stationLayer);
    stationMarkers.set(station.id, marker);
  });
}

async function loadStatus() {
  try {
    const res = await fetch("/api/status");
    if (!res.ok) throw new Error(`HTTP ${res.status}`);
    const data = await res.json();
    cachedStatus = data;
    cachedStations = data.stations || [];
    const hubDisk = data.main && data.main.disk;
    const stationBits = (data.stations || []).map((s) => {
      const temps = stationLatestTemp(s);
      return (
        badge(!!s.ok) +
        " " +
        escapeHtml(s.label || s.id) +
        (temps.board != null ? ` ${temps.board.toFixed(1)}°C` : "")
      );
    });
    document.getElementById("header-status").innerHTML = [
      `Hub ${escapeHtml(data.main.advertise_host || "")}`,
      ...stationBits,
      hubDisk && hubDisk.ok ? `${hubDisk.free_gb} GB free` : "",
    ]
      .filter(Boolean)
      .join(" · ");
    renderAmbient(data);
    renderStations(data);
    renderHub(data);
    renderLora(data);
    const loraPanel = document.getElementById("tab-lora");
    if (loraPanel && !loraPanel.hidden) loadLoraTab();
    renderEdgeEvents(data.edge_events || []);
    applySiteLocation(data.telemetry && data.telemetry.location);
    if (mapReady) {
      renderStationMarkers(data.stations || []);
      if (validLatLng(data.telemetry && data.telemetry.location)) {
        const key = gatewayFocusKey(data.telemetry.location);
        if (key && key !== lastGatewayFocusKey) {
          focusMapOnGatewayGps(data.telemetry.location, [], { force: false });
        }
      }
    }
    renderAlerts(data.telemetry && data.telemetry.recent_alerts);
    fillNotifyForm(data.telemetry && data.telemetry.alert_config);
    const thr = (data.telemetry && data.telemetry.alert_config && data.telemetry.alert_config.voltage_min_v) || "4.60";
    const vmin = document.getElementById("voltage-min");
    if (vmin && !vmin.matches(":active")) {
      vmin.value = thr;
      document.getElementById("voltage-min-val").textContent = Number(thr).toFixed(2);
    }
  } catch (err) {
    document.getElementById("header-status").innerHTML = `<span class="bad">${escapeHtml(
      err.message
    )}</span>`;
  }
}

function applySiteLocation(loc) {
  const text = formatLocation(loc);
  document.querySelectorAll("[data-site-location]").forEach((el) => {
    el.innerHTML = text;
  });
  const gps = document.getElementById("gps-latest");
  if (gps) {
    gps.innerHTML = loc
      ? `${formatLocation(loc)}<br/><span class="tiny">${
          loc.ts ? new Date(loc.ts * 1000).toLocaleString() : ""
        } · ${escapeHtml(loc.fix_source || loc.source || "gateway")}</span>`
      : "No GPS fix stored yet.";
  }
}

function validLatLng(loc) {
  if (!loc) return null;
  const lat = Number(loc.latitude);
  const lon = Number(loc.longitude);
  if (!Number.isFinite(lat) || !Number.isFinite(lon)) return null;
  if (Math.abs(lat) < 1e-8 && Math.abs(lon) < 1e-8) return null;
  return [lat, lon];
}

function gatewayFocusKey(loc) {
  const ll = validLatLng(loc);
  if (!ll) return "";
  return `${ll[0].toFixed(5)},${ll[1].toFixed(5)}`;
}

function focusMapOnGatewayGps(latest, trackPoints = [], { force = false } = {}) {
  if (!mapReady || !map) return false;
  const latestLl = validLatLng(latest);
  const track = (trackPoints || [])
    .map((p) => validLatLng(p))
    .filter(Boolean);
  if (!latestLl && !track.length) return false;
  const key = gatewayFocusKey(latest) || `${track[track.length - 1][0].toFixed(5)},${track[track.length - 1][1].toFixed(5)}`;
  if (!force && mapUserMoved && key === lastGatewayFocusKey) return false;
  lastGatewayFocusKey = key;
  mapUserMoved = false;
  const run = () => {
    map.invalidateSize();
    if (track.length >= 2) {
      const bounds = L.latLngBounds(track);
      if (latestLl) bounds.extend(latestLl);
      if (bounds.isValid()) {
        map.fitBounds(bounds, { padding: [36, 36], maxZoom: 17 });
        return;
      }
    }
    map.setView(latestLl || track[track.length - 1], 16, { animate: true });
  };
  run();
  setTimeout(run, 80);
  return true;
}

/* -------- map -------- */

function ensureMap() {
  if (mapReady) {
    mapUserMoved = false;
    setTimeout(() => map && map.invalidateSize(), 50);
    refreshMapData({ focus: true });
    return;
  }
  const bootstrap =
    validLatLng(cachedStatus && cachedStatus.telemetry && cachedStatus.telemetry.location) ||
    [29.6, -95.6];
  map = L.map("map", { zoomControl: true }).setView(bootstrap, bootstrap[0] === 29.6 ? 11 : 16);
  L.tileLayer("https://{s}.tile.openstreetmap.org/{z}/{x}/{y}.png", {
    maxZoom: 19,
    attribution: "&copy; OpenStreetMap",
  }).addTo(map);
  gpsLayer = L.layerGroup().addTo(map);
  stationLayer = L.layerGroup().addTo(map);
  switchLayer = L.layerGroup().addTo(map);
  featureLayer = L.layerGroup().addTo(map);
  const layerBindings = [
    ["layer-stations", stationLayer],
    ["layer-switches", switchLayer],
    ["layer-features", featureLayer],
    ["layer-gps", gpsLayer],
  ];
  layerBindings.forEach(([elId, layer]) => {
    const cb = document.getElementById(elId);
    if (!cb) return;
    if (!cb.checked) map.removeLayer(layer);
    cb.addEventListener("change", () => {
      if (cb.checked) layer.addTo(map);
      else map.removeLayer(layer);
    });
  });
  map.on("dragstart zoomstart", () => {
    mapUserMoved = true;
  });
  map.on("click", (ev) => {
    document.getElementById("feature-lat").value = ev.latlng.lat.toFixed(6);
    document.getElementById("feature-lon").value = ev.latlng.lng.toFixed(6);
    if (draftMarker) map.removeLayer(draftMarker);
    draftMarker = L.circleMarker(ev.latlng, {
      radius: 7,
      color: "#c4a35a",
      fillColor: "#c4a35a",
      fillOpacity: 0.7,
    }).addTo(map);
  });
  mapReady = true;
  refreshMapData({ focus: true });
}

function featureDivIcon(type) {
  const key = type === "pi" ? "station" : type; // legacy Raspberry Pi markers
  const glyph = MARKER_ICON[key] || MARKER_ICON.other;
  return L.divIcon({
    className: "rmlab-marker",
    html: `<span class="marker-chip">${glyph}</span>`,
    iconSize: [28, 28],
    iconAnchor: [14, 14],
  });
}

async function refreshMapData({ focus = false } = {}) {
  if (!mapReady) return;
  const [locData, featData, swData] = await Promise.all([
    fetch("/api/locations?since_s=2592000&limit=5000").then((r) => r.json()),
    fetch("/api/map/features").then((r) => r.json()),
    fetch("/api/switches").then((r) => r.json()).catch(() => ({ switches: cachedSwitches })),
  ]);
  if (swData && Array.isArray(swData.switches)) {
    cachedSwitches = swData.switches;
  }
  gpsLayer.clearLayers();
  const points = (locData.points || [])
    .slice()
    .sort((a, b) => Number(a.ts || 0) - Number(b.ts || 0));
  const latest = locData.latest || (points.length ? points[points.length - 1] : null);
  const latestLl = validLatLng(latest);
  if (points.length) {
    const latlngs = points.map((p) => validLatLng(p)).filter(Boolean);
    if (latlngs.length >= 2) {
      L.polyline(latlngs, { color: "#6fbf7a", weight: 3, opacity: 0.85 }).addTo(gpsLayer);
    }
  }
  if (latestLl) {
    L.circleMarker(latestLl, {
      radius: 9,
      color: "#6fbf7a",
      fillColor: "#6fbf7a",
      fillOpacity: 0.95,
    })
      .bindPopup(
        `LoRa gateway GPS<br/>${formatLocation(latest)}<br/><span class="tiny">${escapeHtml(
          latest.fix_source || latest.source || ""
        )}</span>`
      )
      .addTo(gpsLayer);
  }
  applySiteLocation(latest);
  renderStationMarkers(cachedStations || (cachedStatus && cachedStatus.stations) || []);
  renderStationList(cachedStations || (cachedStatus && cachedStatus.stations) || []);
  renderSwitchMarkers(cachedSwitches);
  renderMapSwitchList(cachedSwitches);

  featureLayer.clearLayers();
  featureMarkers.clear();
  const features = featData.features || [];
  features.forEach((f) => {
    const marker = L.marker([f.latitude, f.longitude], {
      icon: featureDivIcon(f.marker_type),
      draggable: true,
    });
    marker.bindPopup(
      `<strong>${escapeHtml(f.name)}</strong><br/>${escapeHtml(f.marker_type)}<br/>${escapeHtml(
        f.description || ""
      )}`
    );
    marker.on("click", () => selectFeature(f));
    marker.on("dragend", async () => {
      const ll = marker.getLatLng();
      await fetch(`/api/map/features/${f.id}`, {
        method: "PATCH",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ latitude: ll.lat, longitude: ll.lng }),
      });
      refreshMapData();
    });
    marker.addTo(featureLayer);
    featureMarkers.set(f.id, marker);
  });

  const list = document.getElementById("feature-list");
  list.innerHTML = features.length
    ? features
        .map(
          (f) => `<button type="button" class="feature-item" data-id="${f.id}">
            <span><span class="marker-chip">${MARKER_ICON[f.marker_type] || "•"}</span>${escapeHtml(
              f.name
            )}</span>
            <span class="muted">${escapeHtml(f.marker_type)}</span>
          </button>`
        )
        .join("")
    : `<p class="muted">None yet. Click the map and save a feature.</p>`;
  list.querySelectorAll(".feature-item").forEach((btn) => {
    btn.addEventListener("click", () => {
      const f = features.find((x) => String(x.id) === btn.dataset.id);
      if (f) selectFeature(f);
    });
  });

  // Prefer LoRa gateway GPS for map focus; saved features stay visible but don't pull the view away.
  if (latestLl || points.length) {
    focusMapOnGatewayGps(latest, points, { force: focus });
  } else if (focus && features.length) {
    const bounds = features.map((f) => [f.latitude, f.longitude]);
    map.fitBounds(bounds, { padding: [30, 30], maxZoom: 15 });
  }
}

function selectFeature(f) {
  document.getElementById("feature-id").value = f.id;
  document.getElementById("feature-name").value = f.name || "";
  document.getElementById("feature-type").value = f.marker_type || "interest";
  document.getElementById("feature-lat").value = Number(f.latitude).toFixed(6);
  document.getElementById("feature-lon").value = Number(f.longitude).toFixed(6);
  document.getElementById("feature-desc").value = f.description || "";
  document.getElementById("feature-delete").hidden = false;
  document.querySelectorAll(".feature-item").forEach((el) => {
    el.classList.toggle("active", String(el.dataset.id) === String(f.id));
  });
  const marker = featureMarkers.get(f.id);
  if (marker) {
    map.panTo(marker.getLatLng());
    marker.openPopup();
  }
}

function clearFeatureForm() {
  document.getElementById("feature-form").reset();
  document.getElementById("feature-id").value = "";
  document.getElementById("feature-delete").hidden = true;
  document.getElementById("feature-status").textContent = "";
  if (draftMarker) {
    map.removeLayer(draftMarker);
    draftMarker = null;
  }
}

function bindMapForm() {
  document.getElementById("feature-form").addEventListener("submit", async (ev) => {
    ev.preventDefault();
    const status = document.getElementById("feature-status");
    const id = document.getElementById("feature-id").value;
    const payload = {
      name: document.getElementById("feature-name").value.trim(),
      marker_type: document.getElementById("feature-type").value,
      latitude: Number(document.getElementById("feature-lat").value),
      longitude: Number(document.getElementById("feature-lon").value),
      description: document.getElementById("feature-desc").value,
    };
    status.textContent = "Saving…";
    try {
      const res = await fetch(id ? `/api/map/features/${id}` : "/api/map/features", {
        method: id ? "PATCH" : "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify(payload),
      });
      const data = await res.json();
      if (!res.ok) throw new Error(data.detail || `HTTP ${res.status}`);
      status.textContent = "Saved";
      clearFeatureForm();
      refreshMapData();
    } catch (err) {
      status.textContent = err.message;
    }
  });
  document.getElementById("feature-clear").addEventListener("click", clearFeatureForm);
  document.getElementById("feature-delete").addEventListener("click", async () => {
    const id = document.getElementById("feature-id").value;
    if (!id) return;
    if (!confirm("Delete this map feature?")) return;
    await fetch(`/api/map/features/${id}`, { method: "DELETE" });
    clearFeatureForm();
    refreshMapData();
  });
  document.getElementById("feature-use-gps").addEventListener("click", async () => {
    const data = await fetch("/api/locations?since_s=2592000&limit=10").then((r) => r.json());
    const loc = data.latest;
    if (!loc || !validLatLng(loc)) {
      document.getElementById("feature-status").textContent = "No GPS fix available";
      return;
    }
    document.getElementById("feature-lat").value = Number(loc.latitude).toFixed(6);
    document.getElementById("feature-lon").value = Number(loc.longitude).toFixed(6);
    document.getElementById("feature-status").textContent = "Filled from latest GPS";
  });
  document.getElementById("map-recenter-gps").addEventListener("click", async () => {
    mapUserMoved = false;
    const data = await fetch("/api/locations?since_s=2592000&limit=5000").then((r) => r.json());
    const points = (data.points || []).slice().sort((a, b) => Number(a.ts || 0) - Number(b.ts || 0));
    const latest = data.latest || (points.length ? points[points.length - 1] : null);
    if (!focusMapOnGatewayGps(latest, points, { force: true })) {
      document.getElementById("feature-status").textContent = "No gateway GPS fix to center on";
    }
  });
}

/* -------- switches -------- */

const SWITCH_DRIVER_LABELS = {
  shelly_rpc: "Shelly (Gen2/3/4 RPC)",
  tasmota: "Tasmota (HTTP)",
  mock: "Mock (local test)",
};

function switchStateMeta(sw) {
  if (!sw) return { label: "unknown", cls: "is-unknown", markerCls: "switch-marker-off" };
  if (sw.driver !== "mock" && !sw.reachable && sw.last_checked_ts) {
    return { label: "offline", cls: "is-offline", markerCls: "switch-marker-offline" };
  }
  if (sw.state === "on") {
    return { label: "on", cls: "is-on", markerCls: "switch-marker-on" };
  }
  if (sw.state === "off") {
    return { label: "off", cls: "is-off", markerCls: "switch-marker-off" };
  }
  return { label: "unknown", cls: "is-unknown", markerCls: "switch-marker-off" };
}

function formatSwitchChecked(ts) {
  if (!ts) return "never";
  try {
    return new Date(Number(ts) * 1000).toLocaleTimeString();
  } catch (_err) {
    return "—";
  }
}

function renderMapSwitchList(items) {
  const list = document.getElementById("map-switch-list");
  if (!list) return;
  const rows = items || [];
  list.innerHTML = rows.length
    ? rows
        .map((sw) => {
          const meta = switchStateMeta(sw);
          return `<button type="button" class="feature-item map-switch-item" data-switch="${sw.id}">
            <span><span class="marker-chip">${MARKER_ICON.switch}</span>${escapeHtml(sw.name)}</span>
            <span class="switch-badge ${meta.cls}">${escapeHtml(meta.label)}</span>
          </button>`;
        })
        .join("")
    : `<p class="muted">None yet.</p>`;
  list.querySelectorAll(".map-switch-item").forEach((btn) => {
    btn.addEventListener("click", () => {
      const id = Number(btn.dataset.switch);
      const sw = (cachedSwitches || []).find((x) => x.id === id);
      if (!sw) return;
      const ll = validLatLng(sw);
      const cb = document.getElementById("layer-switches");
      if (cb && !cb.checked && mapReady && switchLayer) {
        cb.checked = true;
        switchLayer.addTo(map);
      }
      if (mapReady && ll) {
        map.panTo(ll);
        const marker = switchMarkers.get(id);
        if (marker) marker.openPopup();
      } else {
        activateTab("switches");
        selectSwitchForEdit(sw);
      }
    });
  });
}

function renderSwitchMarkers(items) {
  if (!mapReady || !switchLayer) return;
  switchLayer.clearLayers();
  switchMarkers.clear();
  (items || []).forEach((sw) => {
    const ll = validLatLng(sw);
    if (!ll) return;
    const meta = switchStateMeta(sw);
    const icon = L.divIcon({
      className: `rmlab-marker ${meta.markerCls}`,
      html: `<span class="marker-chip">${MARKER_ICON.switch}</span>`,
      iconSize: [28, 28],
      iconAnchor: [14, 14],
    });
    const marker = L.marker(ll, {
      icon,
      draggable: true,
      title: sw.name,
    });
    const powerBit = sw.power_w != null && Number.isFinite(Number(sw.power_w))
      ? ` &middot; ${Number(sw.power_w).toFixed(1)} W`
      : "";
    marker.bindPopup(
      `<strong>${escapeHtml(sw.name)}</strong><br/>` +
        `Switch (${escapeHtml(meta.label.toUpperCase())}${powerBit})<br/>` +
        `${formatLocation(sw)}` +
        (sw.description ? `<br/>${escapeHtml(sw.description)}` : "")
    );
    marker.on("dragend", async () => {
      const next = marker.getLatLng();
      try {
        const res = await fetch(`/api/switches/${sw.id}`, {
          method: "PATCH",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ latitude: next.lat, longitude: next.lng }),
        });
        if (!res.ok) throw new Error(`HTTP ${res.status}`);
        const data = await res.json();
        if (data.switch) upsertCachedSwitch(data.switch);
      } catch (err) {
        marker.setLatLng(ll);
        console.warn("switch GPS save failed", err);
      }
    });
    marker.addTo(switchLayer);
    switchMarkers.set(sw.id, marker);
  });
}

function upsertCachedSwitch(sw) {
  const idx = cachedSwitches.findIndex((x) => x.id === sw.id);
  if (idx >= 0) cachedSwitches[idx] = sw;
  else cachedSwitches.push(sw);
  cachedSwitches.sort((a, b) => String(a.name).localeCompare(String(b.name)) || a.id - b.id);
  renderSwitches();
  renderSwitchMarkers(cachedSwitches);
  renderMapSwitchList(cachedSwitches);
}

function renderSwitches() {
  const root = document.getElementById("switch-list");
  if (!root) return;
  const rows = cachedSwitches || [];
  if (!rows.length) {
    root.innerHTML = `<p class="muted">No switches yet. Add one using the form (choose <em>Mock</em> to test without hardware).</p>`;
    return;
  }
  root.innerHTML = rows
    .map((sw) => {
      const meta = switchStateMeta(sw);
      const driverLabel = SWITCH_DRIVER_LABELS[sw.driver] || sw.driver;
      const endpoint = sw.driver === "mock" ? "local" : escapeHtml(sw.host || "—");
      const powerText = sw.power_w != null && Number.isFinite(Number(sw.power_w))
        ? `${Number(sw.power_w).toFixed(1)} W`
        : "—";
      const isOn = sw.state === "on";
      const locText = sw.map_visible ? formatLocation(sw) : "untagged";
      const errRow = sw.last_error
        ? `<div class="row"><span class="muted">Error</span><span class="bad tiny">${escapeHtml(sw.last_error)}</span></div>`
        : "";
      const descBit = sw.description
        ? `<p class="muted tiny" style="margin:0.4rem 0 0">${escapeHtml(sw.description)}</p>`
        : "";
      return `<article class="card switch-card" data-switch-id="${sw.id}">
        <div class="switch-card-head">
          <h3>${MARKER_ICON.switch} ${escapeHtml(sw.name)}</h3>
          <span class="switch-badge ${meta.cls}">${escapeHtml(meta.label)}</span>
        </div>
        <div class="row"><span class="muted">Driver</span><span>${escapeHtml(driverLabel)}</span></div>
        <div class="row"><span class="muted">Host</span><span>${endpoint}</span></div>
        <div class="row"><span class="muted">Channel</span><span>${Number(sw.channel || 0)}</span></div>
        <div class="row"><span class="muted">Power</span><span>${powerText}</span></div>
        <div class="row"><span class="muted">Location</span><span>${locText}</span></div>
        <div class="row"><span class="muted">Checked</span><span>${escapeHtml(formatSwitchChecked(sw.last_checked_ts))}</span></div>
        ${errRow}
        ${descBit}
        <div class="btn-row" style="margin-top:0.75rem">
          <button type="button" class="sw-toggle ${isOn ? "switch-toggle-on" : ""}" data-id="${sw.id}" data-target="${isOn ? "off" : "on"}">${isOn ? "Turn off" : "Turn on"}</button>
          <button type="button" class="ghost sw-refresh" data-id="${sw.id}">Poll</button>
          <button type="button" class="ghost sw-edit" data-id="${sw.id}">Edit</button>
          ${sw.map_visible ? `<button type="button" class="ghost sw-map" data-id="${sw.id}">Map</button>` : ""}
        </div>
      </article>`;
    })
    .join("");

  root.querySelectorAll(".sw-toggle").forEach((btn) => {
    btn.addEventListener("click", () => {
      toggleSwitchState(Number(btn.dataset.id), btn.dataset.target === "on", btn);
    });
  });
  root.querySelectorAll(".sw-refresh").forEach((btn) => {
    btn.addEventListener("click", () => refreshSingleSwitch(Number(btn.dataset.id), btn));
  });
  root.querySelectorAll(".sw-edit").forEach((btn) => {
    btn.addEventListener("click", () => {
      const sw = cachedSwitches.find((x) => x.id === Number(btn.dataset.id));
      if (sw) selectSwitchForEdit(sw);
    });
  });
  root.querySelectorAll(".sw-map").forEach((btn) => {
    btn.addEventListener("click", () => focusSwitchOnMap(Number(btn.dataset.id)));
  });
}

async function loadSwitchesTab({ refresh = false } = {}) {
  const meta = document.getElementById("switches-meta");
  try {
    const res = await fetch(refresh ? "/api/switches/refresh" : "/api/switches", {
      method: refresh ? "POST" : "GET",
    });
    if (!res.ok) throw new Error(`HTTP ${res.status}`);
    const data = await res.json();
    cachedSwitches = data.switches || [];
    renderSwitches();
    renderSwitchMarkers(cachedSwitches);
    renderMapSwitchList(cachedSwitches);
    if (meta) meta.textContent = `${cachedSwitches.length} configured`;
  } catch (err) {
    if (meta) meta.textContent = `Load failed: ${err.message}`;
  }
}

async function refreshSingleSwitch(id, btn) {
  const orig = btn.textContent;
  btn.disabled = true;
  btn.textContent = "…";
  try {
    const res = await fetch(`/api/switches/${id}/refresh`, { method: "POST" });
    const data = await res.json();
    if (!res.ok) throw new Error(data.detail || `HTTP ${res.status}`);
    if (data.switch) upsertCachedSwitch(data.switch);
  } catch (err) {
    const meta = document.getElementById("switches-meta");
    if (meta) meta.textContent = err.message;
  } finally {
    btn.disabled = false;
    btn.textContent = orig;
  }
}

async function toggleSwitchState(id, targetOn, btn) {
  const orig = btn.textContent;
  btn.disabled = true;
  btn.textContent = targetOn ? "Turning on…" : "Turning off…";
  const meta = document.getElementById("switches-meta");
  try {
    const res = await fetch(`/api/switches/${id}/state`, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ on: targetOn }),
    });
    const data = await res.json();
    if (!res.ok) {
      if (data.detail && data.detail.switch) upsertCachedSwitch(data.detail.switch);
      const msg = (data.detail && data.detail.message) || data.detail || `HTTP ${res.status}`;
      throw new Error(typeof msg === "string" ? msg : JSON.stringify(msg));
    }
    if (data.switch) upsertCachedSwitch(data.switch);
    if (meta) meta.textContent = "";
  } catch (err) {
    if (meta) meta.textContent = `Command failed: ${err.message}`;
  } finally {
    btn.disabled = false;
    btn.textContent = orig;
  }
}

function focusSwitchOnMap(id) {
  activateTab("map");
  const cb = document.getElementById("layer-switches");
  if (cb && !cb.checked && mapReady && switchLayer) {
    cb.checked = true;
    switchLayer.addTo(map);
  }
  setTimeout(() => {
    const sw = cachedSwitches.find((x) => x.id === id);
    const ll = sw && validLatLng(sw);
    if (mapReady && ll) {
      map.setView(ll, Math.max(map.getZoom(), 16), { animate: true });
      const marker = switchMarkers.get(id);
      if (marker) marker.openPopup();
    }
  }, 150);
}

function syncSwitchDriverFields() {
  const driver = document.getElementById("switch-driver").value;
  const hostInput = document.getElementById("switch-host");
  if (driver === "mock") {
    hostInput.required = false;
    hostInput.placeholder = "not required for mock";
  } else {
    hostInput.required = true;
    hostInput.placeholder = "192.168.1.50";
  }
}

function selectSwitchForEdit(sw) {
  document.getElementById("switch-form-title").textContent = "Edit switch";
  document.getElementById("switch-id").value = String(sw.id);
  document.getElementById("switch-name").value = sw.name || "";
  document.getElementById("switch-driver").value = sw.driver || "shelly_rpc";
  document.getElementById("switch-host").value = sw.host || "";
  document.getElementById("switch-channel").value = String(sw.channel ?? 0);
  document.getElementById("switch-lat").value = sw.latitude != null ? String(sw.latitude) : "";
  document.getElementById("switch-lon").value = sw.longitude != null ? String(sw.longitude) : "";
  document.getElementById("switch-desc").value = sw.description || "";
  document.getElementById("switch-delete").hidden = false;
  document.getElementById("switch-status").textContent = "";
  syncSwitchDriverFields();
}

function clearSwitchForm() {
  document.getElementById("switch-form").reset();
  document.getElementById("switch-form-title").textContent = "Add switch";
  document.getElementById("switch-id").value = "";
  document.getElementById("switch-channel").value = "0";
  document.getElementById("switch-delete").hidden = true;
  document.getElementById("switch-status").textContent = "";
  syncSwitchDriverFields();
}

function bindSwitchesUi() {
  const form = document.getElementById("switch-form");
  if (!form) return;
  syncSwitchDriverFields();
  document.getElementById("switch-driver").addEventListener("change", syncSwitchDriverFields);

  form.addEventListener("submit", async (ev) => {
    ev.preventDefault();
    const status = document.getElementById("switch-status");
    const id = document.getElementById("switch-id").value;
    const latRaw = document.getElementById("switch-lat").value.trim();
    const lonRaw = document.getElementById("switch-lon").value.trim();
    if ((latRaw === "") !== (lonRaw === "")) {
      status.textContent = "Enter both latitude and longitude, or leave both blank.";
      return;
    }
    const payload = {
      name: document.getElementById("switch-name").value.trim(),
      driver: document.getElementById("switch-driver").value,
      host: document.getElementById("switch-host").value.trim(),
      channel: Number(document.getElementById("switch-channel").value || 0),
      description: document.getElementById("switch-desc").value,
    };
    if (latRaw !== "" && lonRaw !== "") {
      payload.latitude = Number(latRaw);
      payload.longitude = Number(lonRaw);
    } else if (id) {
      payload.clear_location = true;
    }
    status.textContent = "Saving…";
    try {
      const res = await fetch(id ? `/api/switches/${id}` : "/api/switches", {
        method: id ? "PATCH" : "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify(payload),
      });
      const data = await res.json();
      if (!res.ok) throw new Error(data.detail || `HTTP ${res.status}`);
      if (data.switch) upsertCachedSwitch(data.switch);
      clearSwitchForm();
      status.textContent = "Saved";
    } catch (err) {
      status.textContent = err.message;
    }
  });

  document.getElementById("switch-clear").addEventListener("click", clearSwitchForm);
  document.getElementById("switch-delete").addEventListener("click", async () => {
    const id = Number(document.getElementById("switch-id").value);
    if (!id) return;
    if (!confirm("Delete this switch?")) return;
    const res = await fetch(`/api/switches/${id}`, { method: "DELETE" });
    if (res.ok) {
      cachedSwitches = cachedSwitches.filter((x) => x.id !== id);
      clearSwitchForm();
      renderSwitches();
      renderSwitchMarkers(cachedSwitches);
      renderMapSwitchList(cachedSwitches);
    }
  });
  document.getElementById("switch-use-gps").addEventListener("click", async () => {
    const status = document.getElementById("switch-status");
    const data = await fetch("/api/locations?since_s=2592000&limit=10").then((r) => r.json());
    const loc = data.latest;
    if (!loc || !validLatLng(loc)) {
      status.textContent = "No GPS fix available";
      return;
    }
    document.getElementById("switch-lat").value = Number(loc.latitude).toFixed(6);
    document.getElementById("switch-lon").value = Number(loc.longitude).toFixed(6);
    status.textContent = "Filled from latest GPS";
  });
  document.getElementById("switches-refresh").addEventListener("click", async () => {
    const meta = document.getElementById("switches-meta");
    if (meta) meta.textContent = "Polling…";
    await loadSwitchesTab({ refresh: true });
  });
}

/* -------- config / alerts -------- */

function renderAlerts(alerts) {
  const root = document.getElementById("alerts-list");
  if (!root) return;
  if (!alerts || !alerts.length) {
    root.innerHTML = `<p class="muted">No alerts yet.</p>`;
    return;
  }
  root.innerHTML = alerts
    .map(
      (a) => `<article class="card"><h3>${escapeHtml(a.kind)}</h3>
        <div class="row"><span class="muted">When</span><span>${new Date(
          a.ts * 1000
        ).toLocaleString()}</span></div>
        <div class="row"><span class="muted">Message</span><span>${escapeHtml(a.message)}</span></div>
      </article>`
    )
    .join("");
}

function fillNotifyForm(cfg) {
  if (!cfg) return;
  const wh = document.getElementById("notify-webhook");
  const em = document.getElementById("notify-email");
  if (wh && document.activeElement !== wh) wh.value = cfg.notify_webhook_url || "";
  if (em && document.activeElement !== em) em.value = cfg.notify_email || "";
}

function bindConfig() {
  document.getElementById("voltage-min").addEventListener("input", (ev) => {
    document.getElementById("voltage-min-val").textContent = Number(ev.target.value).toFixed(2);
  });
  document.getElementById("voltage-min-apply").addEventListener("click", async () => {
    const voltage_min_v = Number(document.getElementById("voltage-min").value);
    await fetch("/api/alerts/config", {
      method: "PATCH",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ voltage_min_v }),
    });
    loadStatus();
  });
  document.getElementById("notify-apply").addEventListener("click", async () => {
    await fetch("/api/alerts/config", {
      method: "PATCH",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({
        notify_webhook_url: document.getElementById("notify-webhook").value.trim(),
        notify_email: document.getElementById("notify-email").value.trim(),
      }),
    });
    loadStatus();
  });

  const pre = document.getElementById("motion-pre");
  const post = document.getElementById("motion-post");
  const thr = document.getElementById("motion-threshold");
  const show = () => {
    document.getElementById("motion-pre-val").textContent = Number(pre.value).toFixed(1);
    document.getElementById("motion-post-val").textContent = Number(post.value).toFixed(1);
    document.getElementById("motion-threshold-val").textContent = Number(thr.value).toFixed(1);
  };
  pre.addEventListener("input", show);
  post.addEventListener("input", show);
  thr.addEventListener("input", show);
  document.getElementById("motion-apply").addEventListener("click", async () => {
    const status = document.getElementById("motion-status");
    status.textContent = "Saving…";
    try {
      const res = await fetch("/api/jetson/motion", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({
          pre_s: Number(pre.value),
          post_s: Number(post.value),
          threshold: Number(thr.value),
        }),
      });
      if (!res.ok) throw new Error(`HTTP ${res.status}`);
      status.textContent = "Applied on Station 1";
    } catch (err) {
      status.textContent = err.message;
    }
  });
}

async function loadMotionConfig() {
  try {
    const res = await fetch("/api/jetson/motion");
    if (!res.ok) return;
    const data = await res.json();
    const cam = data.motion_camera || data;
    if (cam.pre_s != null) document.getElementById("motion-pre").value = cam.pre_s;
    if (cam.post_s != null) document.getElementById("motion-post").value = cam.post_s;
    if (cam.threshold != null) document.getElementById("motion-threshold").value = cam.threshold;
    document.getElementById("motion-pre").dispatchEvent(new Event("input"));
  } catch (_err) {
    /* offline */
  }
}

/* -------- boot -------- */

bindTabs();
bindSeries();
bindConfig();
bindMapForm();
bindPhotosUi();
bindEventsUi();
bindReportsUi();
bindSwitchesUi();
bindStationManageUi();
loadSeriesTab();
loadCameras();
loadStatus();
loadMotionConfig();
loadSwitchesTab();
setInterval(loadStatus, 5000);
setInterval(() => {
  if (document.getElementById("tab-series").classList.contains("active")) {
    refreshSeriesChart();
  }
  if (document.getElementById("tab-events").classList.contains("active")) {
    loadEventsTab();
  }
  if (document.getElementById("tab-switches").classList.contains("active")) {
    loadSwitchesTab();
  }
}, 15000);
