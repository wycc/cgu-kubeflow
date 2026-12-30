"use strict";

const STATUS = {
  healthy: "🟢 正常",
  warning: "🟡 警告",
  critical: "🔴 異常",
  unknown: "⚪ 無法判斷",
};
const SEVERITY = { critical: "critical", warning: "warning", info: "info" };
const ORDER = { critical: 0, warning: 1, healthy: 2 };

const ACTION_LABEL = { power_on: "開機", shutdown: "關機", reboot: "重啟" };
const OP_STATUS = { running: "執行中", succeeded: "成功", failed: "失敗" };

let state = null;
let previousStatuses = {};
let connected = false;
// Admin-only data from /api/admin; null for the team login.
let admin = null;
let adminLoading = false;
// A backend without the management API (or a failing one) is retried once a minute, quietly.
let adminFailedAt = 0;
// Latest power operation per node, from /api/operations.
let opsByNode = {};
let opsTimer = null;
// The open AI repair panel. Its element survives the card re-render on every live update,
// so the note being typed and the session link are not lost: {node, el, baseline}.
let ai = null;
// The power dialog's current plan.
let pending = null;
// Admin-only GPU holders / idle notebooks from /api/notebooks, and the stop dialog's plan.
let notebooks = null;
let nbTimer = null;
let nbPending = null;

function el(tag, attrs, ...children) {
  const node = document.createElement(tag);
  for (const [key, value] of Object.entries(attrs || {})) {
    if (value === null || value === undefined || value === false) continue;
    if (key === "class") node.className = value;
    else node.setAttribute(key, value === true ? "" : value);
  }
  for (const child of children.flat(Infinity)) {
    if (child === null || child === undefined || child === false) continue;
    node.append(child instanceof Node ? child : document.createTextNode(String(child)));
  }
  return node;
}

// Line icons (24x24), drawn with currentColor. Decorative: every button also has a text label.
const ICONS = {
  terminal: ["M4 5l7 7-7 7", "M13 19h8"],
  alert: ["M10.3 4a2 2 0 0 1 3.4 0l8 14a2 2 0 0 1-1.7 3H4a2 2 0 0 1-1.7-3Z", "M12 9v4", "M12 17h.01"],
  arrow: ["M5 12h14", "M13 6l6 6-6 6"],
  power: ["M12 3v9", "M6.3 6.8a8 8 0 1 0 11.4 0"],
  stop: ["M4 4h16v16H4z"],
  restart: ["M20 5v5h-5", "M19.5 10A8 8 0 1 0 20 14"],
  remote: ["M3 4h18v12H3z", "M8 20h8", "M12 16v4"],
  spark: ["M12 3l2 6 6 2-6 2-2 6-2-6-6-2 6-2z"],
  server: ["M4 4h16v6H4z", "M4 14h16v6H4z", "M8 7h.01", "M8 17h.01"],
  clear: ["M4 7h16", "M9 7V4h6v3", "M6 7l1 13h10l1-13"],
  pulse: ["M2 12h5l3-8 4 16 3-8h5"],
  stuck: ["M7 3h10", "M7 21h10", "M8 3c0 5 8 5 8 9s-8 4-8 9", "M16 3c0 5-8 5-8 9s8 4 8 9"],
  chip: ["M6 6h12v12H6z", "M10 10h4v4h-4z", "M9 2v4", "M15 2v4", "M9 18v4", "M15 18v4", "M2 9h4", "M2 15h4", "M18 9h4", "M18 15h4"],
  shield: ["M12 3l8 3v6c0 5-4 8-8 9-4-1-8-4-8-9V6z", "M9 12l2 2 4-4"],
  history: ["M4 4v5h5", "M4.5 9A8 8 0 1 1 4 13", "M12 8v5l3 2"],
  key: ["M8 11a4 4 0 1 0 0 8 4 4 0 0 0 0-8", "M11 12l9-9", "M16 7l3 3"],
  wrench: ["M21 7a6 6 0 0 1-8 5.7l-8 8a2.1 2.1 0 0 1-3-3l8-8A6 6 0 0 1 17 2l-4 4 4 4 4-4z"],
  gear: ["M12 9a3 3 0 1 0 0 6 3 3 0 0 0 0-6", "M12 2v4", "M12 18v4", "M2 12h4", "M18 12h4", "M5 5l3 3", "M16 16l3 3", "M19 5l-3 3", "M8 16l-3 3"],
};
function icon(name) {
  const ns = "http://www.w3.org/2000/svg";
  const svg = document.createElementNS(ns, "svg");
  svg.setAttribute("viewBox", "0 0 24 24");
  svg.setAttribute("class", "icon");
  svg.setAttribute("aria-hidden", "true");
  for (const d of ICONS[name] || []) {
    const path = document.createElementNS(ns, "path");
    path.setAttribute("d", d);
    svg.append(path);
  }
  return svg;
}

function $(id) { return document.getElementById(id); }

function fmtTime(iso) {
  if (!iso) return "—";
  return new Date(iso).toLocaleString("zh-TW", { hour12: false });
}

function ago(iso) {
  if (!iso) return "";
  const seconds = Math.max(0, Math.round((Date.now() - new Date(iso).getTime()) / 1000));
  if (seconds < 60) return `${seconds} 秒前`;
  if (seconds < 3600) return `${Math.floor(seconds / 60)} 分鐘前`;
  return `${Math.floor(seconds / 3600)} 小時前`;
}

function quantityToNumber(value) {
  if (value === undefined || value === null) return null;
  const match = String(value).match(/^([0-9.]+)([a-zA-Z]*)$/);
  if (!match) return null;
  const units = { n: 1e-9, u: 1e-6, m: 1e-3, "": 1, k: 1e3, K: 1e3, M: 1e6, G: 1e9, T: 1e12,
    Ki: 1024, Mi: 1024 ** 2, Gi: 1024 ** 3, Ti: 1024 ** 4 };
  return units[match[2]] === undefined ? null : Number(match[1]) * units[match[2]];
}

function fmtMemory(value) {
  const bytes = quantityToNumber(value);
  return bytes === null ? "?" : `${(bytes / 1024 ** 3).toFixed(0)} GiB`;
}

const HEALTH = { healthy: "正常", warning: "警告", critical: "異常", unknown: "無法判斷" };

function graphic(tag, attrs, ...children) {
  const shape = document.createElementNS("http://www.w3.org/2000/svg", tag);
  for (const [key, value] of Object.entries(attrs)) shape.setAttribute(key, value);
  shape.append(...children);
  return shape;
}

// Navigate to existing cards without activating any of their controls.
function overviewLink(node, cls, title, ...content) {
  const button = el("button", { type: "button", class: cls, title, disabled: !node }, ...content);
  if (node) button.addEventListener("click", () => {
    if ($("only-problems").checked && node.status === "healthy") {
      $("only-problems").checked = false;
      renderNodes(state.report);
    }
    const card = [...$("nodes").children].find((item) => item.dataset.node === node.name);
    if (!card) return;
    card.tabIndex = -1;
    card.focus({ preventScroll: true });
    const header = document.querySelector(".topbar");
    const offset = getComputedStyle(header).position === "sticky" ? header.offsetHeight : 0;
    window.scrollBy(0, card.getBoundingClientRect().top - offset - 12);
  });
  return button;
}

function renderBanner(report) {
  if (!report && !state.failure) return;
  const status = state.failure || report?.error || !report?.summary?.nodes_total ? "unknown" : report.overall_status;
  $("banner").className = `banner ${status}`;
  $("banner-status").replaceChildren(icon(status === "healthy" ? "shield" : "alert"), HEALTH[status]);
  const detail = $("banner-detail");
  if (state.failure || report.error) {
    detail.textContent = state.failure ? `健診程式錯誤：${state.failure}`
      : `健診無法執行：${report.error.reason}（${report.error.detail || report.error.source}）。節點狀態未知。`;
    return;
  }
  const nodes = report.nodes.filter(n => n.status === status);
  const cluster = report.cluster_findings.find(f => f.severity === status);
  const issue = nodes[0]?.findings.find(f => f.severity === status);
  const count = report.summary.warning + report.summary.critical;
  const message = cluster?.message || (status === "healthy" ? "所有節點運作正常"
    : issue ? `${nodes[0].name} · ${issue.message}` : `共 ${report.summary.nodes_total} 台節點`);
  detail.replaceChildren(
    el("span", {}, message, count > 1 && !cluster ? `，另有 ${count - 1} 台需留意` : "",
      report.incomplete ? "（部分資料缺漏）" : ""),
    el("small", {}, "只做診斷，不會自動修復"));
  if (!cluster && issue && status !== "healthy") {
    detail.append(overviewLink(nodes[0], "jump", `查看 ${nodes[0].name}`, "查看節點", icon("arrow")));
  }
}

function panel(name, title, extra, ...body) {
  return el("section", { class: `overview-panel overview-${name}` },
    el("div", { class: "overview-head" }, el("h2", {}, icon(name), title), extra), ...body);
}

function healthPanel(report) {
  const summary = report.summary;
  const total = summary.nodes_total;
  const ring = graphic("svg", { viewBox: "0 0 120 120", "aria-hidden": "true" });
  const legend = el("div", { class: "health-legend" });
  const circle = { cx: 60, cy: 60, r: 51, pathLength: 100, "stroke-width": 12, fill: "none" };
  let offset = 0;
  if (!total) ring.append(graphic("circle", { ...circle, stroke: "var(--border)" }));
  for (const status of ["healthy", "warning", "critical"]) {
    const count = summary[status];
    if (count) {
      const length = count / total * 100;
      const gap = count === total ? 0 : Math.min(length / 3, 1);
      ring.append(graphic("circle", { ...circle, class: `tone-${status}`, stroke: "currentColor",
        transform: "rotate(-90 60 60)", "stroke-dasharray": `${length - gap} 100`,
        "stroke-dashoffset": -offset - gap / 2 }));
      offset += length;
    }
    const first = report.nodes.find(n => n.status === status);
    legend.append(overviewLink(first, "health-item", first ? `前往${HEALTH[status]}節點 ${first.name}` : "",
      el("i", { class: `status-dot tone-${status}` }), HEALTH[status], el("strong", {}, count), icon("arrow")));
  }
  return panel("server", "節點健康", null, el("div", { class: "health-body" },
    el("div", { class: "health-ring" }, ring, el("div", {}, el("strong", {}, total), "台節點")), legend));
}

function gpuDrawing() {
  const card = graphic("svg", { class: "gpu-drawing", viewBox: "0 0 120 64", "aria-hidden": "true",
    fill: "none", stroke: "currentColor", "stroke-width": 1.8, "stroke-linejoin": "round" },
    graphic("path", { d: "M1 5h9v53M11 10h97l8 8v30l-5 5H11zM23 54v5h19v-5m5 0v5h40v-5" }),
    graphic("path", { d: "M11 10h97l8 8v30l-5 5H11z", fill: "currentColor", opacity: .09 }),
    graphic("path", { d: "M16 15h7m79 33h7M59 16h8m-8 31h8" }));
  for (const x of [39, 87]) {
    const fan = graphic("g", { transform: `translate(${x} 31.5)` },
      graphic("circle", { r: 17 }), graphic("circle", { r: 4 }));
    const rotor = graphic("g", { class: "gpu-rotor" });
    fan.append(rotor);
    for (let i = 0; i < 7; i++) rotor.append(graphic("path", { transform: `rotate(${360 * i / 7})`,
      d: "M0 -4Q-6 -9 -1 -14Q6 -14 4 -12Q0 -9 2 -4Z", fill: "currentColor", stroke: "none", opacity: .75 }));
    card.append(fan);
  }
  return card;
}

// Keep the same SVG and animation phase across live tile renders.
const gpuArt = gpuDrawing();
const reducedMotion = matchMedia("(prefers-reduced-motion: reduce)");

function gpuAllocation() {
  const snap = notebooks?.snapshot;
  if (!isAdmin() || !connected || !notebooks?.configured || notebooks.stale || notebooks.loadFailed ||
      snap?.error || !Array.isArray(snap?.gpu_nodes)) return null;
  const nodes = state.report.nodes.filter(n => n.gpu.gpu_node);
  if (nodes.length !== snap.gpu_nodes.length) return null;
  let held = 0, total = 0;
  for (const node of nodes) {
    const row = snap.gpu_nodes.find(r => r.node === node.name);
    if (node.ready !== "True" || node.gpu.stale || !row || row.allocatable !== node.gpu.allocatable ||
        !Number.isInteger(row.allocatable) || row.allocatable <= 0 ||
        !Number.isInteger(row.allocated) || row.allocated < 0 || row.allocated > row.allocatable) return null;
    held += row.allocated;
    total += row.allocatable;
  }
  return total ? { held, total } : null;
}

function updateGpuFans() {
  const label = $("gpu-allocation");
  const load = label && gpuAllocation();
  if (label) {
    label.textContent = load ? `工作占用 ${load.held} / ${load.total} 張` : "占用資料暫缺";
    label.closest(".gpu-figure").title = load
      ? `依工作占用張數調速，非 GPU 運算使用率或實際風扇轉速。清單更新於 ${fmtTime(notebooks.snapshot.generated_at)}（每 5 分鐘）`
      : "等待有效的 GPU 占用清單";
  }
  for (const rotor of gpuArt.querySelectorAll(".gpu-rotor")) {
    const spin = rotor.getAnimations()[0];
    if (!load || reducedMotion.matches || document.hidden) {
      spin?.pause();
      continue;
    }
    // A slow idle revolution takes 6 seconds. Full allocation is eight times faster.
    const animation = spin || rotor.animate(
      [{ transform: "rotate(0deg)" }, { transform: "rotate(360deg)" }],
      { duration: 6000, iterations: Infinity }
    );
    const rate = 1 + 7 * load.held / load.total;
    if (animation.playbackRate !== rate) animation.updatePlaybackRate(rate);
    if (animation.playState === "paused") animation.play();
  }
}

function gpuPanel(report) {
  const gpu = report.summary.gpu;
  const nodes = report.nodes.filter(n => n.gpu.gpu_node);
  const list = el("div", { class: "gpu-legend" });
  for (const node of nodes) {
    list.append(overviewLink(node, "gpu-link", `查看 ${node.name}`,
      el("i", { class: `status-dot tone-${node.status}` }), el("b", {}, node.name),
      el("span", {}, node.gpu.stale ? "舊值" : `外掛 ${pluginText(node.gpu)}`), icon("arrow")));
  }
  if (!nodes.length) list.append("未偵測到 GPU 節點");
  const value = (key) => nodes.some(n => n.gpu[key] == null) ? "—" : gpu[key + "_total"] ?? "—";
  return panel("chip", "GPU 資源", el("span", {}, `${gpu.gpu_nodes} 台 GPU 節點`),
    el("div", { class: "gpu-figure" },
      el("div", {}, el("div", { title: "Kubernetes 回報的可分配總量，已分配給工作負載的 GPU 也計入其中" },
          el("strong", {}, value("allocatable")), ` / ${value("capacity")} 張`),
        el("small", {}, `可分配 / 容量 · 預期 ${gpu.expected_total ?? "未設定"}`),
        isAdmin() && nodes.length ? el("small", { id: "gpu-allocation" }) : null), gpuArt), list);
}

const METRICS = { cpu: "CPU", memory: "記憶體" };
function percent(ratio) {
  if (!Number.isFinite(ratio)) return "—";
  return ratio > 0 && ratio < .001 ? "<0.1%" : `${+(ratio * 100).toFixed(1)}%`;
}

function resourceRows(report) {
  const rows = el("div", { class: "resource-rows" },
    el("div", { class: "resource-grid" }, "節點",
      Object.entries(METRICS).map(([key, label]) => el("span", { class: `key-${key}` }, label))));
  for (const node of report.nodes) {
    const usage = node.resources.usage;
    const bars = Object.keys(METRICS).map(key => {
      const ratio = usage?.available ? usage[key + "_ratio"] : null;
      const fill = el("i", {});
      if (Number.isFinite(ratio)) fill.style.width = `${Math.min(100, ratio * 100)}%`;
      return el("span", { class: `usage-meter key-${key}`, "aria-label": `${METRICS[key]} ${percent(ratio)}` },
        el("span", {}, fill), percent(ratio));
    });
    rows.append(overviewLink(node, "resource-grid", `查看 ${node.name} · ${HEALTH[node.status]}`,
      el("span", {}, el("i", { class: `status-dot tone-${node.status}` }), el("b", {}, node.name)), bars));
  }
  if (!report.nodes.length) rows.append("沒有節點資料");
  return rows;
}

// Use the same denominator as the node cards. Do not silently average partial samples.
function clusterSample(report) {
  const point = { time: Date.parse(report.generated_at) };
  if (report.error || !report.nodes?.length || report.scope?.full === false) return point;
  for (const key of Object.keys(METRICS)) {
    let used = 0, total = 0;
    for (const { resources } of report.nodes) {
      const amount = quantityToNumber(resources?.usage?.raw?.[key]);
      const capacity = quantityToNumber(resources?.allocatable?.[key]);
      if (!resources?.usage?.available || !Number.isFinite(amount) || !(capacity > 0)) {
        total = 0;
        break;
      }
      used += amount;
      total += capacity;
    }
    if (total) point[key] = used / total;
  }
  return point;
}

let showTrend = false;
const DAY_MS = 86400000;
let samples = null;
let samplesAt = 0;
let samplesPending = null;

// Only fetch full reports when the trend is opened. Cache aggregates, never raw reports.
async function loadSamples(end) {
  if (samplesPending) return samplesPending;
  if (samples && Math.abs(end - samplesAt) < 300000) return samples;
  samplesPending = (async () => {
    const response = await fetch("/api/history", { cache: "no-store" });
    if (!response.ok) throw new Error();
    const rows = (await response.json()).filter(r => r.scope === "full" &&
      Date.parse(r.generated_at) > end - DAY_MS && Date.parse(r.generated_at) < end);
    const points = await Promise.all(rows.slice(0, 12).map(async r => {
      try {
        const res = await fetch(`/api/report/${encodeURIComponent(r.report_id)}`);
        if (res.ok) return clusterSample(await res.json());
      } catch { /* Retain a gap for missing snapshots. */ }
      return { time: Date.parse(r.generated_at) };
    }));
    samplesAt = end;
    samples = points;
    return points;
  })();
  try { return await samplesPending; }
  finally { samplesPending = null; }
}

async function drawTrend(container, report) {
  const current = clusterSample(report);
  let history;
  try { history = await loadSamples(current.time); }
  catch { container.textContent = "無法讀取歷史報告，請稍後再試。"; return; }
  if (!container.isConnected) return;
  const start = current.time - DAY_MS;
  const points = history.filter(p => p.time >= start && p.time < current.time)
    .sort((a, b) => a.time - b.time).concat(current);
  if (!points.slice(0, -1).some(p => p.cpu != null || p.memory != null)) {
    container.textContent = "近 24 小時沒有可用的歷史用量資料。";
    return;
  }
  const ceiling = Math.max(.5, ...points.map(p => Math.ceil(Math.max(p.cpu || 0, p.memory || 0) * 2) / 2));
  const x = p => 100 * (p.time - start) / DAY_MS;
  const y = value => 100 * (1 - value / ceiling);
  const plot = el("div", { class: "trend-plot" });
  for (const value of [ceiling, ceiling / 2, 0]) {
    const tick = el("span", { class: "trend-tick" }, percent(value));
    tick.style.top = `${y(value)}%`;
    plot.append(tick);
  }
  const svg = graphic("svg", { viewBox: "0 0 100 100", preserveAspectRatio: "none", "aria-hidden": "true" });
  plot.append(svg);
  for (const key of Object.keys(METRICS)) {
    let d = "", move = true;
    for (const point of points) {
      if (point[key] == null) { move = true; continue; }
      d += `${move ? "M" : "L"}${x(point)} ${y(point[key])}`;
      move = false;
    }
    if (d) svg.append(graphic("path", { d, fill: "none", stroke: `var(--${key})`,
      "stroke-width": 2, "vector-effect": "non-scaling-stroke" }));
  }
  const readout = el("div", { class: "trend-readout" });
  const clock = ms => new Date(ms).toTimeString().slice(0, 5);
  for (const p of points) {
    const button = el("button", { type: "button", class: "trend-point",
      "aria-label": `${fmtTime(p.time)} CPU ${percent(p.cpu)} 記憶體 ${percent(p.memory)}` });
    button.style.left = `${x(p)}%`;
    for (const key of Object.keys(METRICS)) {
      if (p[key] == null) continue;
      const dot = el("i", { class: `key-${key}` });
      dot.style.top = `${y(p[key])}%`;
      button.append(dot);
    }
    const select = () => {
      plot.querySelector(".selected")?.classList.remove("selected");
      button.classList.add("selected");
      readout.replaceChildren(`${p === current ? "最新" : "快照"} ${clock(p.time)}`,
        ...Object.entries(METRICS).map(([key, label]) =>
          el("span", { class: `key-${key}` }, `${label} ${percent(p[key])}`)));
    };
    for (const event of ["focus", "pointerenter", "click"]) button.addEventListener(event, select);
    plot.append(button);
    if (p === current) select();
  }
  container.replaceChildren(readout, plot, el("div", { class: "trend-axis" },
    [0, 1, 2, 3, 4].map(i => el("span", {}, i === 4 ? "最新" : clock(start + i * DAY_MS / 4)))));
}

function resourcePanel(report) {
  const toggle = el("div", { class: "resource-switch", role: "group", "aria-label": "用量檢視" });
  const body = el("div", { class: "resource-body" });
  const title = el("span", {});
  function update() {
    title.textContent = showTrend ? "叢集使用率" : "資源使用率";
    [...toggle.children].forEach((btn, i) => btn.setAttribute("aria-pressed", String(Boolean(i) === showTrend)));
    if (!showTrend) body.replaceChildren(resourceRows(report));
    else {
      const trend = el("div", { class: "trend", title: "叢集使用量合計 ÷ 可分配資源合計，依存檔快照與最新健診繪製" }, "載入歷史報告…");
      body.replaceChildren(trend);
      drawTrend(trend, report);
    }
  }
  for (const label of ["各節點", "近 24 小時"]) {
    const button = el("button", { type: "button" }, label);
    button.addEventListener("click", () => { showTrend = button === toggle.lastChild; update(); });
    toggle.append(button);
  }
  update();
  return panel("pulse", title, toggle, body);
}

function renderTiles(report) {
  const tiles = $("tiles");
  tiles.setAttribute("aria-label", "叢集總覽");
  const active = tiles.contains(document.activeElement) && document.activeElement;
  tiles.replaceChildren();
  if (!report || report.error || state.failure) return;
  tiles.append(healthPanel(report), resourcePanel(report), gpuPanel(report));
  if (active) {
    const same = [...tiles.querySelectorAll("button")].find(b => b.className === active.className &&
      (b.title ? b.title === active.title : b.textContent === active.textContent));
    same?.focus({ preventScroll: true });
  }
}

function usageRow(label, ratio, detail) {
  if (ratio === undefined || ratio === null) return [el("dt", {}, label), el("dd", {}, detail)];
  const pct = Math.round(ratio * 100);
  const bar = el("div", { class: `bar ${ratio >= 0.9 ? "high" : ""}` }, el("span", {}));
  bar.firstChild.style.width = `${Math.min(pct, 100)}%`;
  return [el("dt", {}, label), el("dd", {}, `${pct}% · ${detail}`, bar)];
}

function pluginText(gpu) {
  if (!gpu.gpu_node) return "—";
  if (gpu.device_plugin === null) return "無法讀取";
  if (!gpu.device_plugin.length) return "缺少";
  return gpu.device_plugin.some((p) => p.ready) ? "Ready" : "Not Ready";
}

// Rule-assigned numbers rank causes; showing them as percentages would overstate them.
function confidenceLabel(confidence) {
  if (confidence >= 0.75) return "較可能";
  if (confidence >= 0.6) return "可能";
  return "證據不足，僅供參考";
}

function podUsage(pod, code) {
  const amount = code === "high_cpu_usage"
    ? `${pod.usage.toFixed(1)} 核`
    : `${(pod.usage / 1024 ** 3).toFixed(1)} GiB`;
  const share = pod.share_of_node === null || pod.share_of_node === undefined
    ? "" : ` · 佔節點 ${Math.round(pod.share_of_node * 100)}%`;
  return `${amount}${share}`;
}

function topPods(f) {
  const pods = f.evidence && f.evidence.top_pods;
  if (!pods || !pods.length) return null;
  return el("ol", { class: "top-pods" }, pods.map((p) =>
    el("li", {}, el("code", {}, `${p.namespace}/${p.name}`), " ", el("span", { class: "conf" }, podUsage(p, f.code)))));
}

function findingList(findings) {
  if (!findings.length) return null;
  return el("ul", { class: "findings" }, findings.map((f) =>
    el("li", {},
      el("span", { class: `pill ${SEVERITY[f.severity]}` }, f.severity),
      el("span", {}, f.message, el("div", { class: "code" }, f.code), topPods(f)))));
}

function diagnosis(causes, recs, handoff) {
  if (!causes.length && !recs.length) return null;
  return el("details", {},
    el("summary", {}, "推測原因與建議"),
    causes.length ? el("h4", {}, "推測原因（解讀，非已證實）") : null,
    causes.length ? el("ul", {}, causes.map((c) =>
      el("li", {}, c.description, " ", el("span", { class: "conf" }, `${confidenceLabel(c.confidence)} · ${c.cause}`)))) : null,
    causes.length ? el("p", { class: "hint" }, "可能程度是規則的經驗值，未經統計校準，只用來排序。") : null,
    recs.length ? el("h4", {}, "建議（不會自動執行）") : null,
    recs.length ? el("ul", {}, recs.map((r) => el("li", {}, r.detail))) : null,
    handoff ? el("div", { class: "handoff" },
      `交給 ${handoff.skill}：先執行 ${handoff.first_tool}('${handoff.node_name}')`) : null);
}

function isAdmin() { return Boolean(state && state.viewer && state.viewer.is_admin); }

const ERRORS = {
  admin_only: "需要管理者帳號",
  no_current_report: "目前沒有健診結果",
  node_not_in_report: "最新健診沒有這台 Node",
  opencode_api_unavailable: "未設定 OpenCode API，請改用複製提示",
  opencode_failed: "OpenCode 建立工作階段失敗",
  skill_not_loaded: "OpenCode 沒有載入這個 skill",
  too_soon: "剛建立過，請稍候再試",
  executor_unavailable: "執行器無法使用",
  executor_refused: "執行器沒有執行",
  confirmation_required: "缺少確認",
  invalid_params: "參數不正確",
  confirmation_mismatch: "Node 名稱不符",
  reason_required: "請填寫原因",
  blocked: "前置檢查未通過",
  operation_in_progress: "這台 Node 已有操作在執行",
  bmc_not_configured: "未設定 BMC 位址",
  ack_required: "請勾選已通知使用者、已確認 checkpoint",
  workloads_changed: "受影響的工作負載有變動，請重新檢查清單",
  notify_required: "請勾選已通知使用者",
  invalid_notebook: "Notebook 名稱格式錯誤",
  invalid_approved_workload_uids: "受影響工作負載清單格式錯誤",
  invalid_acknowledged_local_data_uids: "同意遺失暫存資料的工作不在受影響清單內，請重新打開視窗",
  unknown_tool: "這台 Node 沒有這個工具",
  quick_failed: "初步結果整理失敗",
};

// Reboots go to the executor (mode "ssh") when one is configured; everything else is a dry-run.
const isLive = (mode) => mode === "ssh";
const modeTag = (mode) => (isLive(mode) ? "SSH" : "模擬");

function errorText(body, status) {
  const code = body && body.error;
  const base = ERRORS[code] || code || `HTTP ${status}`;
  return body && body.detail ? `${base}：${body.detail}` : base;
}

// Every management call goes through here; failures become {ok:false}, never exceptions.
async function api(path, options) {
  const opts = { cache: "no-store", ...(options || {}) };
  if (opts.json !== undefined) {
    opts.method = opts.method || "POST";
    opts.headers = { "Content-Type": "application/json", "X-Node-Health": "1" };
    opts.body = JSON.stringify(opts.json);
    delete opts.json;
  }
  try {
    const response = await fetch(path, opts);
    let body = null;
    try { body = await response.json(); } catch (err) { body = null; }
    return { ok: response.ok, status: response.status, body };
  } catch (err) {
    return { ok: false, status: 0, body: { error: "網路錯誤，請確認連線" } };
  }
}

let toastTimer = null;
function toast(text, tone) {
  const box = $("toast");
  box.textContent = text;
  box.className = `toast ${tone || ""}`;
  box.hidden = false;
  clearTimeout(toastTimer);
  toastTimer = setTimeout(() => { box.hidden = true; }, 5000);
}

async function copyText(text, button, label) {
  try {
    await navigator.clipboard.writeText(text);
  } catch (err) {
    const area = el("textarea", {});
    area.value = text;
    (button.closest("dialog") || document.body).append(area);
    area.select();
    document.execCommand("copy");
    area.remove();
  }
  button.textContent = "已複製";
  setTimeout(() => { button.textContent = label; }, 2000);
}

function openCodeLink(label) {
  return state.opencode_url
    ? el("a", { href: state.opencode_url, target: "_blank", rel: "noopener noreferrer" }, label || "開啟 OpenCode Web ↗")
    : null;
}

function problemCount(nodeName) {
  const node = state && state.report && !state.report.error
    ? state.report.nodes.find((n) => n.name === nodeName) : null;
  return node ? node.findings.filter((f) => f.severity !== "info").length : null;
}

// --- AI repair (node-maintenance in OpenCode) ---

function openAi(name, excerpt = "") {
  if (!excerpt && ai && ai.node === name) { closeAi(); return; }
  const body = el("div", { class: "ai-body" }, "產生診斷提示中…");
  const note = el("input", { type: "text", maxlength: "300", placeholder: "補充說明（選填，例如使用者回報的現象）", "aria-label": "補充說明" });
  const close = el("button", { type: "button", class: "link" }, "關閉");
  close.addEventListener("click", closeAi);
  note.value = excerpt;
  // Keep the preview (and what "複製提示" copies) in sync with the note.
  note.addEventListener("change", () => { if (ai && ai.note === note) loadAiPrompt(); });
  ai = {
    node: name,
    baseline: problemCount(name),
    note,
    body,
    el: el("div", { class: "ai-panel" },
      el("div", { class: "ai-head" }, el("strong", {}, `AI 修復：${name}`), close),
      el("p", { class: "hint" },
        "會在 OpenCode 建立新的工作階段，帶入這台 Node 的健診證據並載入 node-maintenance skill。AI 只先做唯讀診斷；任何修復都要你在 OpenCode 裡明確同意。"),
      note,
      body),
  };
  renderNodes(state.report);
  loadAiPrompt();
}

function closeAi() {
  ai = null;
  renderNodes(state.report);
}

async function loadAiPrompt() {
  const current = ai;
  const res = await api("/api/opencode/prompt", { json: { kind: "node", node: current.node, note: current.note.value } });
  if (ai !== current) return;
  if (!res.ok) { current.body.replaceChildren(el("p", { class: "form-error" }, `無法產生提示：${errorText(res.body, res.status)}`)); return; }
  current.prompt = res.body.prompt;
  renderAiBody(current);
}

function renderAiBody(current) {
  const text = el("textarea", { readonly: true, rows: "9", "aria-label": "OpenCode 診斷提示" });
  text.value = current.prompt;
  const apiReady = admin && admin.opencode.api && admin.node_skill.available !== false;
  const start = el("button", { type: "button", class: "primary" }, "在 OpenCode 開始分析");
  start.disabled = !apiReady;
  start.title = apiReady ? "" : (admin && admin.opencode.error) || "OpenCode 沒有載入 node-maintenance";
  start.addEventListener("click", () => startAiSession(current, start));
  const copy = el("button", { type: "button" }, "複製提示");
  copy.addEventListener("click", () => copyText(text.value, copy, "複製提示"));
  current.body.replaceChildren(
    el("details", {}, el("summary", {}, "預覽送出的提示"), text),
    el("div", { class: "handoff-actions" }, start, copy, openCodeLink()),
    ...(current.result ? [current.result] : []));
}

async function startAiSession(current, button) {
  button.disabled = true;
  button.textContent = "建立中…";
  const res = await api("/api/opencode/session", { json: { kind: "node", node: current.node, note: current.note.value } });
  button.textContent = "在 OpenCode 開始分析";
  button.disabled = false;
  if (!res.ok) {
    current.result = el("p", { class: "form-error" }, `${errorText(res.body, res.status)}。可改用「複製提示」貼到 OpenCode。`);
  } else {
    current.baseline = problemCount(current.node);
    const recheck = el("button", { type: "button" }, "修復後重新檢查");
    recheck.addEventListener("click", checkNow);
    current.tracker = el("span", { class: "tracker" });
    current.result = el("div", { class: "ai-result" },
      el("p", {}, res.body.prompt_sent ? "✅ 已建立工作階段並送出診斷提示。" : `⚠️ 已建立工作階段，但提示沒有送出（${res.body.warning}），請貼上提示。`),
      el("div", { class: "handoff-actions" },
        el("a", { href: res.body.url, target: "_blank", rel: "noopener noreferrer", class: "button-link" }, "開啟 OpenCode 工作階段 ↗"),
        recheck, current.tracker));
    toast(`已在 OpenCode 建立「AI 修復 ${current.node}」工作階段`, "ok");
    loadAudit();
  }
  if (ai === current) { renderAiBody(current); updateTracker(); }
}

// After a session starts, show whether the node's problems went away on later checks.
function updateTracker() {
  if (!ai || !ai.tracker) return;
  const now = problemCount(ai.node);
  if (now === null) { ai.tracker.textContent = "最新健診沒有這台 Node"; return; }
  ai.tracker.textContent = now === 0
    ? `✅ 目前沒有警告或異常（開始時 ${ai.baseline ?? "?"} 個）`
    : `目前 ${now} 個警告／異常（開始時 ${ai.baseline ?? "?"} 個）`;
}

// --- Node actions: BMC, power, AI repair ---

function opLine(node) {
  const op = opsByNode[node.name];
  if (!op || !isAdmin()) return null;
  if (op.action === "reboot") return rebootLine(op);
  const done = op.steps.filter((s) => s.status === "simulated" || s.status === "done").length;
  const tag = modeTag(op.mode);
  if (op.resolved) {
    // Cleared with 清除維護紀錄: the full failure stays in 操作紀錄.
    return el("div", { class: "op-line resolved" },
      `${op.action_label}（${tag}）${OP_STATUS[op.status]} · ${fmtTime(op.finished_at)} · 已由 ${op.resolved.user || "?"} 在 ${fmtTime(op.resolved.at)} 清除維護紀錄，Node 已恢復`);
  }
  const text = op.status === "running"
    ? `${op.action_label}（${tag}）執行中 · 步驟 ${Math.min(done + 1, op.steps.length)}/${op.steps.length}：${(op.steps.find((s) => s.status === "running") || {}).text || ""}`
    : `${op.action_label}（${tag}）${OP_STATUS[op.status]} · ${fmtTime(op.finished_at)} · ${op.user || ""}`
      + (op.status === "failed" && op.result ? ` · ${op.result}` : "");
  return el("div", { class: `op-line ${op.status}` }, text);
}

function actionBar(node) {
  if (!isAdmin()) return null;
  const bmc = admin && admin.bmc[node.name];
  const running = opsByNode[node.name] && opsByNode[node.name].status === "running";
  const bmcBody = (note) => [icon("remote"), el("span", { class: "pw-name" }, "BMC"), el("span", { class: "pw-mode" }, note)];
  const bmcLink = bmc
    ? el("a", { class: "pw", href: `/api/nodes/${encodeURIComponent(node.name)}/bmc`, target: "_blank", rel: "noopener noreferrer", title: bmc.note || "在新分頁開啟 BMC 管理介面" }, bmcBody("開新分頁"))
    : el("button", { type: "button", class: "pw", disabled: true, title: admin ? "尚未設定這台 Node 的 BMC 位址" : "載入中" }, bmcBody("未設定"));
  const power = Object.entries(ACTION_LABEL).map(([action, label]) => {
    const live = isLive((admin && admin.power_modes && admin.power_modes[action]) || "dry-run");
    const [mode, note] = !live ? ["sim", "只是模擬"] : canReachHost(node) ? ["real", "真的執行"] : ["off", "不支援"];
    const button = el("button", { type: "button", class: `pw ${mode}` },
      icon(POWER_ICON[action]), el("span", { class: "pw-name" }, label), el("span", { class: "pw-mode" }, note));
    button.title = { sim: "只演練流程，不會動到主機", real: "會先檢查並請你確認，才會真的執行", off: "這台 Node 不能由平台重啟" }[mode];
    button.disabled = !admin || running;
    button.addEventListener("click", () => openPowerDialog(node.name, action));
    return button;
  });
  const problems = node.status !== "healthy" || node.findings.length;
  const open = ai && ai.node === node.name;
  const repair = el("button", { type: "button", class: `ai-button${problems ? " primary" : ""}` }, icon("spark"), open ? "收合 AI 修復" : "AI 修復");
  repair.addEventListener("click", () => openAi(node.name));
  const terminal = el("button", { type: "button", class: "ai-button terminal-open", disabled: !admin },
    icon("terminal"), "終端機");
  terminal.addEventListener("click", () => nodeConsole.open(node.name));
  return el("div", { class: "actions" },
    el("div", { class: "pw-grid" }, bmcLink, ...power),
    el("div", { class: "node-actions" }, repair, terminal));
}

const POWER_ICON = { power_on: "power", shutdown: "stop", reboot: "restart" };
// Icon and one short line for each Node tool; tool.description stays as the tooltip.
const TOOL_FACE = {
  "node-diagnose": ["pulse", "整體狀況好不好"],
  "node-stuck-pods": ["stuck", "找出卡住的原因"],
  "node-gpu": ["chip", "誰在用、有沒有閒置"],
  "node-preflight": ["shield", "重啟會卡在哪裡"],
  "node-history": ["history", "最近有什麼變化"],
};
const toolTile = (iconName, title, brief, tag) => el("button", { type: "button", class: "tile-btn" },
  icon(iconName), el("span", { class: "tile-text" },
    el("span", { class: "tile-name" }, title, tag ? el("span", { class: "wtag gpu" }, tag) : null),
    el("span", { class: "tile-brief" }, brief)));

// Per-Node OpenCode tools: those that fit this Node (same rules as web.py node_tools_for).
const nodeToolResults = {};
function nodeToolsFor(node) {
  if (!admin || !admin.node_tools) return [];
  const worker = !(node.roles || []).some((r) => r === "control-plane" || r === "master")
    && node.name.split(".")[0] !== admin.dashboard_host;
  const gpu = Boolean(node.gpu && node.gpu.gpu_node);
  return admin.node_tools.filter((t) => t.applies === "all" || (t.applies === "gpu" && gpu) || (t.applies === "worker" && worker));
}

// Host check and maintenance record: run by the executor, which holds the SSH key.
const hostResults = {};
const REASON_TEXT = {
  node_not_in_inventory: "主機清單裡沒有這台",
  ssh_unavailable_or_timeout: "SSH 連不上或逾時",
  boot_id_not_a_uuid: "讀到的開機編號格式不對",
};
const CAUSE_TEXT = {
  node_conditions_unhealthy: "Node 狀態不正常",
  host_gpu_probe_failed_or_count_mismatch: "顯示卡檢查失敗，或數量不對",
  gpu_resource_not_fully_registered: "Kubernetes 看到的 GPU 比預期少",
  gpu_device_plugin_not_ready: "GPU 外掛（device plugin）還沒準備好",
};

const chip = (ok, iconName, name, value) => el("li", { class: ok === null ? "chip" : `chip ${ok ? "good" : "bad"}` },
  icon(iconName), el("span", { class: "chip-name" }, name), el("span", { class: "chip-value" }, `${ok === null ? "" : ok ? "✓ " : "✕ "}${value}`));

// "boot_id_unreadable:returncode=255": ssh itself exits 255 when it cannot connect or log in.
function hostReasonText(reason) {
  if (REASON_TEXT[reason]) return REASON_TEXT[reason];
  const code = /^boot_id_unreadable:returncode=(\d+)$/.exec(reason || "");
  if (code) return code[1] === "255" ? "SSH 連不上（逾時、拒絕連線或金鑰不符）" : `SSH 連上了，但讀不到開機編號（代碼 ${code[1]}）`;
  return reason || "原因不明";
}

function hostRows(host) {
  if (host.status !== "OK") {
    const why = hostReasonText(host.reason);
    return [chip(false, "key", "登入主機", why),
      el("li", { class: "chip-note" }, `看不到主機，不代表主機壞了。${host.ssh_target ? `（${host.ssh_target}）` : ""}`)];
  }
  const gpu = host.gpu || {};
  const services = Object.entries(host.services || {}).map(([name, active]) =>
    chip(active, "gear", name, active ? "執行中" : "沒有執行，或讀不到"));
  const card = gpu.status === "not_expected" ? chip(null, "chip", "顯示卡", "不需檢查")
    : chip(gpu.status === "healthy", "chip", "顯示卡", `${gpu.count ?? "?"} 張／應有 ${gpu.expected ?? "?"} 張`);
  // Services and the GPU probe already have their own chip.
  const causes = (host.causes || []).filter((c) => !c.startsWith("service_inactive_or_probe_failed:")
    && c !== "host_gpu_probe_failed_or_count_mismatch");
  return [chip(true, "key", "登入主機", "可以"), ...services, card,
    ...causes.map((c) => el("li", { class: "chip-note bad" }, `✕ ${CAUSE_TEXT[c] || c}`))];
}

const canReachHost = (node) => Boolean(admin && admin.executor && (admin.executor.allowed_nodes || []).includes(node.name));

function hostButtons(node) {
  if (!canReachHost(node)) return [];
  const check = toolTile("server", "檢查主機", "服務和顯示卡正常嗎");
  check.title = "由執行器登入主機，檢查服務和顯示卡。只看，不改";
  check.disabled = Boolean(hostResults[node.name] && hostResults[node.name].loading);
  check.addEventListener("click", () => checkHost(node.name));
  if (!node.maintenance) return [check];
  const clear = toolTile("clear", "清除維護紀錄…", "上次維護沒有收尾", "需確認");
  clear.title = "先檢查主機是否正常，你確認後才會清除";
  clear.addEventListener("click", () => openResume(node.name));
  return [check, clear];
}

async function checkHost(name) {
  hostResults[name] = { loading: true };
  renderNodes(state.report);
  const res = await api(`/api/nodes/${encodeURIComponent(name)}/host-check`, { json: {} });
  hostResults[name] = res.ok ? { host: res.body.host, at: new Date().toISOString() } : { error: errorText(res.body, res.status) };
  renderNodes(state.report);
  loadAudit();
}

function hostResult(node) {
  const r = hostResults[node.name];
  if (!r) return null;
  return el("div", { class: "node-tools-result" },
    r.loading ? el("span", { class: "hint" }, "正在登入主機檢查…")
      : r.error ? el("span", { class: "form-error" }, r.error)
      : [el("span", { class: "hint" }, `主機檢查結果 · ${fmtTime(r.at)}`), el("ul", { class: "host-list" }, hostRows(r.host))]);
}

let resumePending = null;
const RESUME_STAGE = { cordoned: "停止排程之後", drained: "工作移走之後", reboot_requested: "送出重啟之後" };

async function openResume(name) {
  resumePending = { node: name, plan: null };
  $("resume-title").textContent = `清除 ${name} 的維護紀錄`;
  $("resume-plan").replaceChildren();
  $("resume-reason").value = "";
  $("resume-error").textContent = "";
  renderVerdict("resume-summary", { tone: "pending", title: "檢查中…", detail: "執行器正在登入主機，確認它是否正常。" });
  updateResume();
  $("resume-dialog").showModal();
  const res = await api(`/api/nodes/${encodeURIComponent(name)}/resume-plan`);
  if (!resumePending || resumePending.node !== name) return;
  if (!res.ok) {
    renderVerdict("resume-summary", { tone: "crit", title: "⛔ 無法檢查", detail: errorText(res.body, res.status) });
    return;
  }
  const plan = res.body;
  resumePending.plan = plan;
  renderVerdict("resume-summary", plan.blockers.length
    ? { tone: "crit", title: "⛔ 現在不能清除", items: plan.blockers.map((text) => ({ text })) }
    : { tone: "ok", title: "✅ 可以清除", detail: "主機檢查通過。填寫原因（至少 4 個字）後按「清除維護紀錄」。" });
  $("resume-plan").replaceChildren(
    el("h4", {}, "會做什麼"),
    el("ul", { class: "plan-list" },
      el("li", {}, `移除 ${name} 的維護紀錄（上次停在：${RESUME_STAGE[plan.stage] || plan.stage || "不明"}）`),
      el("li", {}, plan.restore_schedulable ? "讓新的工作可以排到這台 Node" : "這台 Node 原本就停止排程，會維持停止"),
      el("li", {}, "不會重啟，也不會移動任何工作")),
    el("h4", {}, "主機檢查結果"),
    el("ul", { class: "host-list" }, hostRows(plan.host)));
  updateResume();
}

function updateResume() {
  const plan = resumePending && resumePending.plan;
  $("resume-submit").disabled = !(plan && !plan.blockers.length && $("resume-reason").value.trim().length >= 4);
}

async function submitResume(event) {
  event.preventDefault();
  if (!resumePending || !resumePending.plan) return;
  const { node, plan } = resumePending;
  $("resume-submit").disabled = true;
  const res = await api(`/api/nodes/${encodeURIComponent(node)}/resume`, {
    json: { reason: $("resume-reason").value.trim(), confirm: true, operation_id: plan.operation_id },
  });
  loadAudit();
  if (!res.ok) {
    $("resume-error").textContent = errorText(res.body, res.status);
    updateResume();
    return;
  }
  resumePending = null;
  $("resume-dialog").close();
  // The host check shown on the card was taken before the recovery; it no longer describes the node.
  delete hostResults[node];
  if (state) renderNodes(state.report);
  toast(`已清除 ${node} 的維護紀錄`, "ok");
  api("/api/check", { json: {} }); // refresh the report so the card drops the record
}

function nodeTools(node) {
  if (!isAdmin()) return null;
  const list = nodeToolsFor(node);
  const host = hostButtons(node);
  if (!list.length && !host.length) return null;
  const busy = nodeToolResults[node.name] && nodeToolResults[node.name].busy;
  const buttons = list.map((tool) => {
    const [iconName, brief] = TOOL_FACE[tool.id] || ["pulse", tool.description];
    const button = toolTile(iconName, tool.title, brief, tool.access === "confirm" ? "需確認" : null);
    button.title = `${tool.description}（先在這裡顯示初步結果，再到 OpenCode 開新的工作階段${tool.access === "read" ? "，只讀不改" : "；修復前會先問你"}）`;
    button.disabled = Boolean(busy);
    button.addEventListener("click", () => runNodeTool(node, tool));
    return button;
  });
  return el("div", { class: "node-tools" },
    host.length ? [el("p", { class: "node-tools-label" }, "直接檢查 · 結果顯示在這裡"),
      el("div", { class: "tile-grid" }, host), hostResult(node)] : null,
    buttons.length ? [el("p", { class: "node-tools-label" }, "請 AI 檢查 · 初步結果顯示在這裡，AI 在 OpenCode 接著查"),
      el("div", { class: "tile-grid" }, buttons)] : null,
    nodeToolResult(node));
}

// One click: the preliminary result (dashboard data, instant) and the OpenCode session in parallel.
async function runNodeTool(node, tool) {
  const name = node.name;
  const entry = { tool: tool.id, title: tool.title, busy: true, quick: { loading: true }, session: null };
  const openSession = admin.opencode.api && tool.available !== false;
  entry.session = openSession ? { loading: true }
    : { error: tool.available === false ? `OpenCode 沒有載入 ${tool.skill}，沒有開 AI 工作階段`
      : `OpenCode API 未啟用（${admin.opencode.error || "未設定"}），沒有開 AI 工作階段` };
  nodeToolResults[name] = entry;
  renderNodes(state.report);
  const current = () => nodeToolResults[name] === entry; // a newer click replaces this one
  const quick = api(`/api/nodes/${encodeURIComponent(name)}/quick?tool=${encodeURIComponent(tool.id)}`).then((res) => {
    if (!current()) return;
    entry.quick = res.ok ? { data: res.body } : { error: errorText(res.body, res.status) };
    renderNodes(state.report);
  });
  const session = !openSession ? Promise.resolve() : api("/api/opencode/session", {
    json: { kind: "node_tool", tool: tool.id, node: name },
  }).then((res) => {
    if (!current()) return;
    entry.session = res.ok ? { url: res.body.url, warning: res.body.prompt_sent ? null : res.body.warning }
      : { error: errorText(res.body, res.status) };
    if (res.ok) toast(`已建立「${tool.title} ${name}」工作階段`, "ok");
    renderNodes(state.report);
    loadAudit();
  });
  await Promise.all([quick, session]);
  if (current()) {
    entry.busy = false;
    renderNodes(state.report);
  }
}

const TONE_MARK = { ok: "✓", warn: "!", crit: "✕", info: "i" };

function quickView(q) {
  if (q.loading) return el("p", { class: "hint" }, "整理初步結果中…");
  if (q.error) return el("p", { class: "form-error" }, `初步結果：${q.error}`);
  const d = q.data;
  return el("div", { class: `quick tone-${d.tone || "unknown"}` },
    el("div", { class: "quick-head" }, el("strong", {}, d.headline),
      el("span", { class: "quick-source" }, `依據：${d.source}`)),
    d.sections.map((sec) => el("div", { class: "quick-section" },
      el("h5", {}, sec.title),
      el("ul", {}, sec.lines.map((line) => el("li", { class: line.tone ? `tone-${line.tone}` : null },
        line.tone && TONE_MARK[line.tone] ? el("span", { class: "quick-mark", "aria-hidden": "true" }, TONE_MARK[line.tone]) : null,
        el("span", {}, line.text)))))),
    d.notes.length ? el("ul", { class: "quick-notes" }, d.notes.map((n) => el("li", {}, n))) : null);
}

function sessionView(s) {
  if (!s) return null;
  if (s.loading) return el("p", { class: "hint" }, "正在 OpenCode 建立 AI 工作階段…");
  if (s.error) return el("p", { class: "form-error" }, s.error);
  return [el("a", { class: "session-link", href: s.url, target: "_blank", rel: "noopener noreferrer" },
    "AI 正在 OpenCode 深入分析 · 開啟工作階段 ↗"),
  s.warning ? el("span", { class: "form-error" }, `提示沒有送出：${s.warning}`) : null];
}

function nodeToolResult(node) {
  const r = nodeToolResults[node.name];
  if (!r) return null;
  const close = el("button", { type: "button", class: "quick-close", title: "關閉", "aria-label": "關閉結果" }, "×");
  close.addEventListener("click", () => { delete nodeToolResults[node.name]; renderNodes(state.report); });
  return el("div", { class: "node-tools-result quick-result" },
    el("div", { class: "quick-title" }, el("span", {}, `初步結果 · ${r.title}`), close),
    quickView(r.quick), sessionView(r.session));
}

// --- Confirmation dialogs ---

// The summary at the top of a dialog: green when it can run (with the steps still missing),
// red when something must be handled first.
function renderVerdict(id, { tone, title, detail, items, note }) {
  $(id).className = `verdict ${tone}`;
  // replaceChildren would print a null as the text "null"; el() skips it, so wrap in one.
  $(id).replaceChildren(el("div", {}, el("strong", {}, title), detail ? el("span", {}, detail) : null,
    items && items.length ? el("ul", {}, items.map((i) => el("li", { class: i.done ? "done" : null }, i.text))) : null,
    note ? el("p", { class: "verdict-note" }, note) : null));
}

// "Pod uses emptyDir…：ns/pod（volumes）" -> "ns/pod"; blockers without a target keep their text.
const blockerSubject = (text) => text.includes("：") ? text.split("：").slice(1).join("：").split("（")[0] : text;

function verdictFor(id, plan, label, todo, button, note) {
  if (plan.blockers.length) {
    // Local-data blockers (they carry a Pod uid) are listed below the summary, grouped; here
    // they are one line each kind, so the summary stays short however many Pods there are.
    const local = plan.blockers.filter((b) => b.uid);
    const ackable = local.filter((b) => b.acknowledgeable).length;
    const items = plan.blockers.filter((b) => !b.uid && !b.summary).map((b) => ({ text: blockerSubject(b.text || String(b)) }));
    const kinds = new Map(); // work that cannot be moved: one line per reason
    for (const b of plan.blockers) if (b.summary) kinds.set(b.summary, (kinds.get(b.summary) || 0) + 1);
    for (const [summary, n] of kinds) items.push({ text: `${n} 個 Pod：${summary}` });
    if (ackable) items.push({ text: `${ackable} 個 Pod 有本機暫存資料：在下方按「同意暫存資料遺失」` });
    if (local.length > ackable) {
      items.push({ text: `${local.length - ackable} 個 Pod 使用 hostPath 資料，不能略過；要先把工作移走或改用 PVC` });
    }
    renderVerdict(id, { tone: "crit", title: `⛔ 不能${label}`,
      detail: `有 ${items.length} 項要先處理，處理完再重新打開這個視窗檢查：`, items });
    return;
  }
  const left = todo.filter((t) => !t.done).length;
  renderVerdict(id, { tone: "ok", title: `✅ 可以${label}`,
    detail: left ? `前置檢查通過。還差 ${left} 步：` : `前置檢查通過，確認都完成了，可以按「${button}」。`,
    items: todo, note });
}

// --- Power dialog ---

// Only an explicitly enabled executor may offer controller-level stops.
let workView = null;
function workloadEnabled() {
  return isAdmin() && Boolean(admin?.executor?.workload_namespaces?.length);
}

function workloadButton(node) {
  const button = el("button", {type: "button", class: "work-open"}, node ? "批次停止此節點的工作…" : "管理工作負載…");
  button.addEventListener("click", () => openWorkloads(node));
  return button;
}

async function openWorkloads(node = "", target = "") {
  if (!workloadEnabled()) return;
  const dialog = $("work-dialog");
  const view = workView = {node, target, rows: [], busy: false};
  $("work-title").textContent = node ? node + " · 重啟前批次停止" : "停止工作負載";
  $("work-body").replaceChildren(el("p", {class:"hint"}, "正在核對控制器、副本和儲存設定…"));
  $("work-message").textContent = "";
  if (!dialog.open) dialog.showModal();
  const response = await api("/api/workloads?node=" + encodeURIComponent(node));
  if (view !== workView || !dialog.open) return;
  if (!response.ok) {
    $("work-body").replaceChildren(el("p", {class:"form-error"}, errorText(response.body,response.status)));
    return;
  }
  const {last, items} = response.body;
  if (last?.status === "running") return watchWorkload(view,last);
  view.rows = target ? items.filter(row => row.target === target) : items;
  const list = el("div", {class:"work-list"});
  const search = el("input", {type:"search", placeholder:"搜尋名稱、命名空間或節點", "aria-label":"搜尋工作"});
  const reason = el("input", {type:"text", maxlength:300, autocomplete:"off"});
  const confirm = el("input", {type:"text", autocomplete:"off", spellcheck:false});
  const notified = el("input", {type:"checkbox"});
  const saved = el("input", {type:"checkbox"});
  const scratch = el("input", {type:"checkbox"});
  const loss = el("label", {class:"ack"}, scratch, "接受選取工作的暫存資料遺失");
  const expected = el("code", {});
  const selection = el("div", {class:"work-selection"});
  const submit = el("button", {type:"button", class:"danger", disabled:true}, "停止選取的工作");
  const review = el("section", {class:"work-confirm", hidden:true}, selection,
    el("label", {class:"ack"}, notified, "已通知相關使用者，確認可中斷服務"),
    el("label", {class:"ack"}, saved, "已確認資料和 checkpoint 持久化，且工作可恢復"),
    loss, el("label", {class:"field"}, "停止原因（至少 4 字，會記錄在操作紀錄）", reason),
    el("label", {class:"field"}, el("span", {}, "請輸入 ", expected, " 確認"), confirm), submit);
  const selected = () => view.rows.filter(row => row.input.checked);
  function update() {
    const rows = selected();
    submit.disabled = view.busy || !rows.length || rows.length > 100 || confirm.value.trim() !== expected.textContent ||
      reason.value.trim().length < 4 || !saved.checked || !notified.checked || (!loss.hidden && !scratch.checked);
  }
  function changeSelection() {
    const rows = selected();
    review.hidden = !rows.length;
    loss.hidden = !rows.some(r => r.scratch);
    notified.checked = saved.checked = scratch.checked = false;
    confirm.value = "";
    expected.textContent = node || rows[0]?.target || "";
    selection.textContent = rows.length > 100 ? "每批最多 100 項" : "已選 " + rows.length + " 項 · " + rows.map(r=>r.target).join("、");
    submit.textContent = "停止 " + rows.length + " 項工作";
    update();
  }
  review.addEventListener("input", update);
  for (const row of view.rows) {
    row.input = el("input", {type:node ? "checkbox":"radio", name:"work-choice", disabled:Boolean(row.blocked)});
    row.input.addEventListener("change",changeSelection);
    const item = el("label", {class:"work-item" + (row.blocked ? " blocked":"")}, row.input,
      el("span", {}, el("strong", {}, row.target),
        el("small", {}, (row.nodes.join("、") || "未排程") + " · " + row.pods + " 個 Pod"),
        el("span", {}, row.effect), row.blocked ? el("small", {class:"work-block"}, row.blocked) : null));
    list.append(item);
    row.item = item;
  }
  search.addEventListener("input", () => {
    for (const row of view.rows) row.item.hidden = !row.item.textContent.toLowerCase().includes(search.value.trim().toLowerCase());
  });
  submit.addEventListener("click",async () => {
    if (view.busy || submit.disabled || view !== workView || !workloadEnabled()) return;
    view.busy = true;
    const json = {node, selected:selected().map(r=>r.review), confirm:confirm.value.trim(), reason:reason.value.trim(),
      notified:notified.checked, checkpoint:saved.checked, scratch:scratch.checked};
    $("work-body").replaceChildren(el("p", {class:"hint"}, "正在重新核對選取的工作，請勿重送。"));
    if (node && pending?.node === node) {
      // Invalidate the old review even if the reply is lost or the operator closes this dialog.
      pending.plan = null;
      $("power-confirm").value = "";
      $("power-summary").replaceChildren();
      $("power-plan").replaceChildren(el("p", {class:"hint"}, "工作清單已變更，請重新開啟重啟預檢。"));
      updatePowerSubmit();
    }
    const result = await api("/api/workloads/stop", {json});
    if (view !== workView || !dialog.open) return;
    if (!result.ok) {
      $("work-body").replaceChildren(el("p", {class:"form-error"}, errorText(result.body,result.status), "。請核對操作紀錄再重新查詢。"));
      return;
    }
    watchWorkload(view,result.body.job);
  });
  $("work-body").replaceChildren(el("p", {class:"hint"}, node ?
    "可複選此節點授權範圍內的工作。未儲存內容會遺失，停止後需手動恢復。完成後重新預檢，不會自動重啟。" :
    "一次選一項。停止會中斷所有列出的副本，記憶體和未儲存內容會遺失。工作需手動恢復。"),
    search, view.rows.length ? list : el("p", {class:"hint"}, "此範圍沒有可列出的工作。"), review);
  if (last) $("work-message").textContent = "上次停止 · " + last.detail + "（" + last.done.length + "/" + last.total + "）";
}

async function watchWorkload(view, job) {
  const dialog = $("work-dialog");
  while (workView === view && dialog.open) {
    const running = job.status === "running";
    const back = el("button", {type:"button"}, view.node ? "重新執行重啟預檢" : "重新查詢工作");
    back.addEventListener("click", () => {
      if (!view.node) return openWorkloads();
      dialog.close();
      pending = null;
      openPowerDialog(view.node,"reboot");
    });
    $("work-message").textContent = (running ? "停止中" : job.detail) + " · " + job.done.length + "/" + job.total;
    const body = el("div", {class:"work-result"}, job.current ? el("p", {}, (running ? "等待停止　":"請人工核對　") + job.current) : null,
      job.done.map(t=>el("div",{}, "✓ 已停止　" + t)),
      !running ? el("p", {class:"hint"}, "已停止的工作不會自動啟動。請核對實際狀態及操作紀錄。") : null,
      !running ? back : null);
    $("work-body").replaceChildren(body);
    if (!running) { loadAudit(); return; }
    await new Promise(resolve=>setTimeout(resolve,1500));
    if (workView !== view || !dialog.open) return;
    const res = await api("/api/workloads/status?id="+encodeURIComponent(job.id));
    if (workView !== view || !dialog.open) return;
    if (!res.ok) {
      $("work-message").textContent = "暫時無法確認結果。請重新開啟工作清單核對，勿重送。";
      return;
    }
    job = res.body.job;
  }
}

async function openPowerDialog(node, action) {
  const dialog = $("power-dialog");
  pending = { node, action, plan: null, acked: new Set() };
  $("power-title").textContent = `${ACTION_LABEL[action]} ${node}`;
  renderPowerMode(node, (admin && admin.power_modes && admin.power_modes[action]) || "dry-run");
  $("power-node").textContent = node;
  $("power-plan").replaceChildren();
  renderVerdict("power-summary", { tone: "pending", title: "檢查中…", detail: "執行器正在確認這台 Node 能不能操作。" });
  $("power-reason").value = "";
  $("power-confirm").value = "";
  $("power-error").textContent = "";
  updatePowerSubmit();
  if (!dialog.open) dialog.showModal();
  const res = await api(`/api/nodes/${encodeURIComponent(node)}/power-plan?action=${action}`);
  if (!pending || pending.node !== node || pending.action !== action) return;
  if (!res.ok) {
    renderVerdict("power-summary", { tone: "crit", title: "⛔ 無法檢查", detail: errorText(res.body, res.status) });
    return;
  }
  renderPlan(res.body);
}

function renderPowerMode(node, mode, blocked = false) {
  const box = $("power-mode");
  box.className = isLive(mode) && !blocked ? "live-warning" : "hint";
  box.textContent = !isLive(mode)
    ? "模擬模式（dry-run）：只檢查條件並演練流程，不會對 Kubernetes、主機或 BMC 送出任何指令。"
    : blocked
      ? `目前不會對 ${node} 做任何事：先處理上面的項目，再重新打開這個視窗。`
      : `⚠️ 實際執行：會真的 cordon、drain 並透過 SSH 重啟 ${node}。請核對工作清單與停機後的恢復方式。`;
  $("power-submit").textContent = isLive(mode) ? `重啟 ${node}` : "開始模擬執行";
}

// The admin accepts losing a Pod's scratch data (emptyDir) for this run only. The
// backend and the executor check it again; hostPath data is never acknowledgeable.
const localData = (plan) => (plan && plan.local_data) || [];
const isAcked = (d) => d.acknowledged || Boolean(pending && pending.acked.has(d.uid));
const activeBlockers = (plan) => plan.blockers.filter((b) => !(b.acknowledgeable && pending && pending.acked.has(b.uid)));
let ackItems = null;

// Dry-run: the Pods whose local data would still stop the real run after the admin's acks.
function remainingStops(plan) {
  const accepted = new Set(localData(plan).filter((d) => d.acknowledgeable && isAcked(d)).map((d) => d.target));
  return ((plan.work || {}).would_block || []).filter((t) => !accepted.has(t));
}

function renderLocal() {
  const box = $("power-local");
  if (!box || !pending || !pending.plan) return;
  const blockers = activeBlockers(pending.plan);
  const inventory = pending.plan.live?.inventory || [];
  for (const cell of document.querySelectorAll("[data-block]")) {
    const r = inventory.find((item) => item.uid === cell.dataset.block);
    if (!r) continue;
    const blocked = r.blocks.some((key) => key !== "node_local_or_ephemeral_data" || !pending.acked.has(r.uid));
    cell.textContent = blocked ? "是" : "否";
    cell.className = blocked ? "form-error" : "";
  }
  // One button confirms every scratch-data Pod at once; hostPath ones can never be confirmed.
  const items = localData(pending.plan);
  // Pods with local data are shown once, in their own grouped section below.
  const shown = new Set(items.map((d) => d.uid));
  const stuck = blockers.filter((b) => b.summary);
  const others = blockers.filter((b) => !b.summary && !(b.uid && shown.has(b.uid)));
  const open = items.filter((d) => d.acknowledgeable && !isAcked(d));
  const revocable = items.filter((d) => d.acknowledgeable && !d.acknowledged && pending.acked.has(d.uid));
  let bulk = null;
  if (open.length) {
    bulk = el("button", { type: "button", class: "warn-btn" }, `同意暫存資料遺失（${open.length} 個）…`);
    bulk.addEventListener("click", () => openAckDialog(open));
  } else if (revocable.length) {
    bulk = el("button", { type: "button", class: "link-btn" }, "撤銷同意");
    bulk.addEventListener("click", () => { revocable.forEach((d) => pending.acked.delete(d.uid)); renderLocal(); updatePowerSubmit(); });
  }
  const warnings = pending.plan.warnings.filter((w) => w.code !== "would_block_live" || remainingStops(pending.plan).length);
  $("power-warnings").replaceChildren(el("div", {},
    warnings.length ? [el("h4", {}, "⚠️ 注意事項"),
      el("ul", { class: "plan-list warnings" }, warnings.map((w) => el("li", {}, w.text)))] : null));
  box.replaceChildren(el("div", {},
    others.length ? [el("h4", {}, "⛔ 阻擋原因"),
      el("ul", { class: "plan-list blockers" }, others.map((b) => el("li", {}, b.text)))] : null,
    stuck.length ? [el("h4", {}, `還要處理（${stuck.length} 個）`),
      el("p", { class: "hint" }, "這些工作搬不走，同意資料遺失也不能跳過。處理完再重新打開這個視窗。"),
      stuckGroups(stuck)] : null,
    items.length ? [el("h4", {}, `暫存資料會遺失（${items.length} 個）`),
      el("div", { class: "local-head" },
        el("p", { class: "hint" }, "重啟後，這些 Pod 的暫存資料（emptyDir）會消失。全部都可以遺失時，按一次同意就好。"),
        bulk),
      localGroups(items)] : null));
}

// Work that cannot be moved, one box per reason with what to do about it.
const STUCK = {
  virtual_machine_running: ["remote", "虛擬機要先關閉", "先通知使用者存檔，再關機。"],
  no_node_with_required_device: ["chip", "別台沒有需要的裝置（例如 GPU）", "先通知使用者存檔，再停止這個工作。"],
  no_node_matches_placement: ["server", "只能在這台執行", "先通知使用者，再停止它；或請管理員改設定。"],
  disruption_budget_blocks_eviction: ["shield", "保護規則（PDB）不准移走", "請管理員處理，不要自行停止。"],
  multiple_disruption_budgets: ["shield", "有多個保護規則（PDB）", "請管理員處理，不要自行停止。"],
  unmanaged_pod: ["server", "沒有控制器，趕走後不會重建", "先通知使用者，確認可以刪掉再刪；要保留就改用 Deployment 等控制器管理。"],
};

// The running Notebook this Pod belongs to, from the collector's list (exact Pod names).
function notebookOfPod(target) {
  const [ns, pod] = [target.split("/")[0], target.split("/").slice(1).join("/")];
  const rows = (notebooks && !notebooks.stale && notebooks.snapshot && notebooks.snapshot.notebooks) || [];
  return rows.find((r) => r.namespace === ns && (r.pods || []).includes(pod)) || null;
}

function stuckGroups(list) {
  const groups = new Map();
  for (const b of list) groups.set(b.reason, [...(groups.get(b.reason) || []), b]);
  return el("div", { class: "stuck" }, [...groups].map(([reason, rows]) => {
    const [iconName, title, todo] = STUCK[reason] || ["shield", rows[0].summary, "請管理員處理。"];
    return el("section", { class: "stuck-group" },
      el("div", { class: "stuck-head" }, icon(iconName), el("div", {},
        el("strong", {}, `${title}（${rows.length} 個）`), el("p", {}, todo))),
      el("ul", {}, rows.map((b) => {
        const target = b.target || b.text;
        // Only work whose fix is "stop it" gets the shortcut; the Notebook dialog asks again.
        const nb = reason.includes("disruption_budget") ? null : notebookOfPod(target);
        let stop = null;
        if (nb) {
          stop = el("button", { type: "button", class: "warn-btn" }, "前往停止…");
          stop.title = `打開 ${nb.namespace}/${nb.notebook} 的停止視窗，確認後才會停止`;
          stop.addEventListener("click", () => {
            $("power-dialog").close();
            openNotebookDialog(nb.namespace, nb.notebook);
          });
        }
        return el("li", {}, el("span", { class: "pod" }, target),
          b.detail ? el("span", { class: "wtag" }, b.detail) : null, stop);
      })));
  }));
}

function openAckDialog(items) {
  ackItems = items;
  $("ack-title").textContent = items.length === 1
    ? `確認：${items[0].target} 的暫存資料會遺失` : `確認：這 ${items.length} 個工作的暫存資料會遺失`;
  $("ack-body").replaceChildren(
    el("ul", { class: "plan-list ack-items" }, items.map((d) =>
      el("li", {}, el("span", {}, d.target), el("span", { class: "hint" }, `（${d.volumes.join("、")}）`)))),
    el("div", { class: "verdict result crit" }, el("ul", {},
    el("li", {}, "Pod 被驅逐或 Node 重開機後，上面這些 emptyDir（包含放在記憶體的暫存）裡的資料會永久消失，不會跟著搬到新的 Node。"),
    el("li", {}, "可以確認的情況：資料是啟動時自動產生的（例如自簽憑證）、快取或暫存檔，真正的資料放在 PVC。"),
    el("li", {}, "其中任何一個不確定時請先取消，問過負責人再確認。"),
    el("li", {}, "這個確認只對這一次操作有效，會寫入操作紀錄。"))));
  $("ack-check").checked = false;
  $("ack-confirm").disabled = true;
  $("ack-dialog").showModal();
}

function confirmAck(event) {
  event.preventDefault();
  if (!ackItems || !$("ack-check").checked || !pending) return;
  ackItems.forEach((d) => pending.acked.add(d.uid));
  ackItems = null;
  $("ack-dialog").close();
  renderLocal();
  updatePowerSubmit();
}

// Pods the executor's preflight (or, in the dry-run, the collector) found; submitting approves
// exactly this list. Without a list the Node counts as busy, so the acknowledgements are needed.
const affectedWork = (plan) => (plan && plan.work && plan.work.items) || (plan && plan.live && plan.live.affected_work) || [];
// A backend without plan.work (older version still running) asks only when the executor listed work.
const needsAck = (plan) => (plan && plan.work
  ? Boolean(plan.work.items.length || !plan.work.known)
  : affectedWork(plan).length > 0);

function workSource(work) {
  if (!work || !work.source) return "";
  if (work.source === "executor") return "執行器剛做的即時檢查";
  return work.generated_at ? `收集器的清單（${ago(work.generated_at)}，每 5 分鐘更新）` : "收集器的清單";
}

// Pods grouped by namespace in collapsible sections: about 100 Pods are unreadable as one
// flat list. Used for the work on the Node and for the Pods with local data.
const KIND_SHORT = { VirtualMachineInstance: "VM" };
const kindOf = (w) => KIND_SHORT[w.owner_kind] || w.owner_kind || "無控制器";
const wtag = (text, cls) => el("span", { class: `wtag${cls ? ` ${cls}` : ""}` }, text);
const nsOf = (it) => it.namespace || String(it.target).split("/")[0];
const podOf = (it) => it.name || String(it.target).split("/").slice(1).join("/");

function nsGroups(items, { row, tags = () => [], hot = () => false }) {
  const groups = new Map();
  for (const it of items) {
    if (!groups.has(nsOf(it))) groups.set(nsOf(it), []);
    groups.get(nsOf(it)).push(it);
  }
  // Few groups: show everything. Many: collapsed, but groups with something unusual stay open.
  const many = groups.size > 6;
  const sections = [...groups.entries()].sort(([a], [b]) => a.localeCompare(b)).map(([ns, list]) => {
    list.sort((a, b) => podOf(a).localeCompare(podOf(b)));
    return el("details", { class: "work-group", open: !many || list.some(hot) },
      el("summary", {}, el("span", { class: "ns" }, ns), el("span", { class: "count" }, String(list.length)), tags(list)),
      el("ul", {}, list.map((it) => el("li", {}, el("span", { class: "pod" }, podOf(it)), row(it)))));
  });
  const toggle = el("button", { type: "button", class: "link-btn" }, many ? "全部展開" : "全部收合");
  toggle.addEventListener("click", () => {
    const open = toggle.textContent === "全部展開";
    sections.forEach((d) => { d.open = open; });
    toggle.textContent = open ? "全部收合" : "全部展開";
  });
  return [el("div", { class: "work-tools" }, `${items.length} 個 Pod，分在 ${groups.size} 個 namespace`, toggle),
    el("div", { class: "work-groups" }, sections)];
}

function workGroups(work) {
  const odd = (w) => Boolean(w.phase && w.phase !== "Running");
  return nsGroups(work, {
    hot: (w) => odd(w) || w.gpus > 0,
    tags: (list) => {
      const kinds = new Map();
      for (const w of list) kinds.set(kindOf(w), (kinds.get(kindOf(w)) || 0) + 1);
      const gpus = list.reduce((n, w) => n + (w.gpus || 0), 0);
      const stuck = list.filter(odd).length;
      return [...[...kinds].map(([k, n]) => wtag(n > 1 ? `${k} ×${n}` : k)),
        gpus ? wtag(`GPU ${gpus}`, "gpu") : null, stuck ? wtag(`${stuck} 個非 Running`, "odd") : null];
    },
    row: (w) => [wtag(kindOf(w)), odd(w) ? wtag(w.phase, "odd") : null, w.gpus ? wtag(`GPU ${w.gpus}`, "gpu") : null],
  });
}

function localGroups(items) {
  const volumes = (d) => d.volumes.slice(0, 4).join("、") + (d.volumes.length > 4 ? ` 等 ${d.volumes.length} 個` : "");
  return nsGroups(items, {
    hot: (d) => !d.acknowledgeable,
    tags: (list) => {
      const host = list.filter((d) => !d.acknowledgeable).length;
      return [host ? wtag(`${host} 個含 hostPath`, "odd") : null,
        list.every((d) => d.acknowledgeable && isAcked(d)) ? wtag("✓ 已確認", "ok") : null];
    },
    row: (d) => [el("span", { class: "vol" }, volumes(d)),
      !d.acknowledgeable ? wtag("含 hostPath，不能略過", "odd") : isAcked(d) ? wtag("✓ 已確認可遺失", "ok") : null],
  });
}

// One row per actual Pod. The controller chain comes from verified owner references.
function impactTable(plan) {
  const live = plan.live;
  if (!live?.node_info) return null;
  const n = live.node_info;
  const resource = (k) => `${n.allocatable[k] ?? "—"} / ${n.capacity[k] ?? "—"}`;
  const actions = {
    retain: ["原地保留", "隨主機中斷，開機後重建"],
    evict: ["依 PDB 驅逐", "服務中斷，須等新 Pod Ready"],
    stop_notebook: ["停止 Notebook", "未存檔內容會遺失，手動啟動"],
    stop_vm: ["VM 改為 Halted", "客體關機，需手動還原 Always"],
    manual: ["人工處理", "請先確認上層資源與資料安全"],
  };
  const rows = live.inventory || [];
  return el("section", { class: "review-info" },
    el("b", {}, `${plan.node}　${n.ip || "IP 未回報"}　Ready ${n.ready}　${n.unschedulable ? "已停止排程" : "允許排程"}`),
    el("p", { class: "hint" }, `可分配 / 總容量　CPU ${resource("cpu")}　記憶體 ${resource("memory")}　GPU ${resource("nvidia.com/gpu")}`),
    el("h4", {}, `受影響的 Pod 與控制器（含系統服務，共 ${rows.length} 個）`),
    rows.length ? el("div", { class: "impact-scroll" }, el("table", { class: "impact-table" },
      el("thead", {}, el("tr", {}, ["Namespace", "工作 / Pod", "類型與狀態", "控制器 / 儲存", "阻擋", "處理與風險"].map((h) => el("th", {}, h)))),
      el("tbody", {}, rows.map((r) => {
        const root = r.chain.at(-1);
        const [action, risk] = actions[r.action] || actions.manual;
        return el("tr", {},
          el("td", {}, r.namespace),
          el("td", {}, el("b", {}, root?.name || r.name), root ? el("small", {}, r.name) : null),
          el("td", {}, root?.kind || "Pod", el("small", {}, r.phase)),
          el("td", {}, r.chain.map((o) => o.kind + "/" + o.name).join(" → ") || "—",
            el("small", {}, r.claims.length ? "PVC " + r.claims.join(", ") : "未掛載 PVC")),
          el("td", { "data-block": r.uid }, r.blocks.length ? "是" : "否"),
          el("td", {}, action, el("small", {}, r.detail || risk)));
      })))) : el("p", { class: "hint" }, "沒有執行中的 Pod。"));
}

const STEP_STATE = {
  pending: "○ 等待中", running: "● 執行中", done: "✓ 已完成", failed: "× 失敗",
  timeout: "◷ 逾時", manual: "！人工介入", simulated: "✓ 已模擬",
};

function elapsed(start, end) {
  if (!start) return "—";
  const delta = Math.max(0, (end ? Date.parse(end) : Date.now()) - Date.parse(start));
  if (delta < 1000 && end) return "< 1 秒";
  return `${Math.floor(delta / 60000)} 分 ${Math.floor(delta / 1000) % 60} 秒`;
}

let pollVersion = 0;
let operationsOffline = false;
let rebootLog = new Map();
const rebootNotices = new Set();

// Only transitions observed by this page give a notice. History never starts a new timer.
function notifyReboot(op) {
  if (rebootNotices.has(op.id)) return;
  rebootNotices.add(op.id);
  setTimeout(() => {
    rebootNotices.delete(op.id);
    $("notice-" + op.id)?.remove();
  }, 5000);
}

function rebootLabel(op) {
  const result = op.timed_out ? "逾時" : OP_STATUS[op.status];
  return `${isLive(op.mode) ? "" : "模擬"}重啟${op.status === "running" ? "中" : result}` +
    (op.manual && !op.resolved ? " · 需要人工介入" : "");
}

// Older executors only send the full step description. Keep it in the expanded list.
const REBOOT_STEP_LABEL = {
  precheck: "前置檢查", cordon: "暫停排程", drain: "移出工作負載",
  wait_replacements: "等待替代工作就緒", reboot: "重啟主機", power_cycle: "重啟主機",
  wait_ready: "等待開機與健康檢查", verify_health: "健康檢查", uncordon: "確認排程狀態",
};

// Segments track executor steps, not an estimate of time remaining.
function rebootBar(op, stale = false) {
  const total = op.steps.length;
  if (!total) return null;
  const completed = op.steps.filter(s => s.status === "done" || s.status === "simulated").length;
  const active = op.steps.find(s => s.status === "running");
  const description = [`已完成 ${completed} / ${total} 步`, active?.label || active?.text,
    stale ? "連線中斷" : ""].filter(Boolean).join("，");
  return el("span", {
    class: "reboot-bar " + (stale ? "stale" : op.status), role: "progressbar",
    "aria-label": op.node + " 重啟進度", "aria-valuenow": completed, "aria-valuemin": 0,
    "aria-valuemax": total, "aria-valuetext": description,
  }, op.steps.map(step => el("span", { class: step.status, "aria-hidden": "true" })));
}

function rebootLine(op) {
  if (op.status !== "running") {
    if (!rebootNotices.has(op.id)) return null;
    const note = op.status === "failed" || op.storage_error ? "請查看操作紀錄"
      : op.stopped?.length ? `有 ${op.stopped.length} 項工作需手動啟動，請查看操作紀錄` : "";
    return el("div", { class: "op-line " + op.status, role: "status", id: "notice-" + op.id },
      [rebootLabel(op), elapsed(op.started_at, op.finished_at), note].filter(Boolean).join(" · "),
      rebootBar(op));
  }
  const stale = operationsOffline || op.stale;
  const current = op.steps.find(s => s.id === op.stage) || op.steps.find(s => s.status === "running");
  const stage = current ? `${op.steps.indexOf(current) + 1}/${op.steps.length} ${current.label || REBOOT_STEP_LABEL[current.id] || current.text}` : "準備中";
  const id = "progress-" + op.id;
  return el("details", { class: "op-line reboot-progress", "data-job": op.id, id, open: $(id)?.open },
    el("summary", { title: "展開或收合重啟步驟" },
      el("strong", {}, rebootLabel(op) + " · " + stage),
      el("span", { class: "reboot-elapsed" }, elapsed(op.started_at, stale ? op.updated_at : null)),
      rebootBar(op, stale),
      stale ? el("div", { class: "form-error" }, "連線中斷，顯示最後紀錄，正在重試。請勿重送重啟。") : null,
      op.storage_error ? el("div", { class: "form-error" }, "紀錄寫入失敗，請檢查磁碟與權限。") : null,
      current?.detail ? el("div", { class: "reboot-wait" }, current.detail,
        current.retry && !stale ? " · 持續重試" : "") : null),
    rebootDetails(op));
}

// What the executor did in one step. Older executors only keep the latest events of the whole job.
function stepLog(op, step) {
  if (step.log) return step.log;
  const rows = [];
  for (const e of op.events || []) {
    if (e.stage !== step.id) continue;
    const row = rows.find(r => r.text === e.detail);
    if (row) { row.last = e.at; row.count++; }
    else rows.push({ text: e.detail, at: e.at, last: e.at, count: 1 });
  }
  if (!rows.length && step.detail && step.checked_at) {
    rows.push({ text: step.detail, at: step.checked_at, last: step.checked_at, count: 1 });
  }
  if (step.id === "reboot" && op.command_at && !rows.some(r => r.text.startsWith("送出 SSH"))) {
    rows.unshift({ text: "送出 SSH 重啟指令", at: op.command_at, last: op.command_at, count: 1 });
  }
  return rows;
}

const STEP_OPEN = ["running", "failed", "timeout", "manual"];

// Open while it runs, folded once done. A manual toggle lasts until the step changes status.
function rebootStep(op, step, index, ended, time) {
  const id = `step-${op.id}-${step.id}`;
  const old = $(id);
  const open = old && old.dataset.status === step.status ? old.open : STEP_OPEN.includes(step.status);
  const rows = stepLog(op, step);
  const bad = ["failed", "timeout", "manual"].includes(step.status);
  return el("li", { class: step.status }, el("details", { id, "data-status": step.status, open },
    el("summary", {},
      el("b", {}, `${index + 1}　${step.label || REBOOT_STEP_LABEL[step.id] || step.id}`),
      el("strong", {}, STEP_STATE[step.status] || step.status),
      step.started_at ? el("span", {}, elapsed(step.started_at, step.finished_at || ended)) : null),
    el("div", { class: "step-log" },
      rows.length ? rows.map(r => el("div", {
        class: (r.wait ? "wait" : "") + (step.status === "running" && r.last === step.checked_at ? " now" : ""),
      }, time(r.at), el("span", {}, r.text), r.count > 1 ? el("small", { title: "最後一次 " + fmtTime(r.last) }, `${r.count} 次`) : null))
        : el("p", {}, step.text),
      step.hint && (bad || step.retry) ? el("p", {}, "建議　" + step.hint) : null)));
}

function rebootDetails(op) {
  const ended = op.finished_at || (op.stale || operationsOffline ? op.updated_at : null);
  const time = (at) => el("time", { title: fmtTime(at) }, at ? fmtTime(at).split(" ").at(-1) : "—");
  return el("div", { class: "reboot-details" },
    el("div", { class: "reboot-meta" },
      op.finished_at ? el("strong", {}, rebootLabel(op) + " · " + elapsed(op.started_at, op.finished_at)) : null,
      el("span", {}, op.ip || "IP 未回報"), el("code", {}, op.executor_job || op.id),
      el("span", {}, "開始 " + fmtTime(op.started_at)),
      el("span", {}, "最後更新 " + fmtTime(op.updated_at || op.started_at))),
    op.result ? el("strong", {}, (op.resolved ? "已人工恢復 · " : "") + op.result) : null,
    el("ol", { class: "reboot-steps" }, op.steps.map((s, i) => rebootStep(op, s, i, ended, time))),
    op.stopped?.length ? el("p", { class: "reboot-next" },
      "已停止，請在健康確認後手動啟動　" + op.stopped.join("、")) : null);
}

function renderPlan(plan) {
  pending.plan = plan;
  renderPowerMode(plan.node, plan.mode);
  const list = (items, cls) => el("ul", { class: `plan-list ${cls}` }, items.map((i) => el("li", {}, i.text)));
  const work = affectedWork(plan);
  const ack = (id, text) => {
    const box = el("input", { type: "checkbox", id });
    box.addEventListener("change", updatePowerSubmit);
    return el("label", { class: "ack" }, box, text);
  };
  const known = !plan.work || plan.work.known;
  const disruptive = plan.action !== "power_on";
  const live = disruptive && (plan.work || plan.live) ? [
    plan.live?.node_info ? null : el("h4", {}, known ? `目前執行中的工作（${work.length}）`
      : plan.work && plan.work.status === "not_checked" ? "目前執行中的工作（未查詢）" : "目前執行中的工作（無法確認）"),
    plan.work && plan.work.source ? el("p", { class: "hint" }, `目標 Node：${plan.node} · 來源：${workSource(plan.work)}`) : null,
    plan.live?.node_info ? null : work.length
      ? workGroups(work)
      // The backend says why the list is missing: not queried (another blocker) or the query failed.
      : el("p", { class: "hint" }, known ? "沒有使用者工作負載受影響。"
        : (plan.work && plan.work.detail) || "拿不到這台 Node 的工作清單，請當作有使用者工作處理。"),
    plan.impact && plan.impact.length ? [el("h4", {}, "可能中斷的影響"), list(plan.impact.map((t) => ({ text: t })), "impact")] : null,
    needsAck(plan) ? [
      ack("power-notified", "已通知相關使用者"),
      ack("power-checkpoint", "已確認訓練 checkpoint 存在持久共享儲存")] : null,
  ] : [];
  // replaceChildren neither flattens arrays nor skips null, so build the list first.
  $("power-plan").replaceChildren(...[
    workloadEnabled() && pending.action === "reboot" && isLive(plan.mode) &&
      admin.executor.allowed_nodes.includes(pending.node) ? workloadButton(pending.node) : null,
    impactTable(plan),
    el("div", { id: "power-local" }),
    el("div", { id: "power-warnings" }),
    live,
    el("h4", {}, isLive(plan.mode) ? "執行流程" : "實際執行時的流程"),
    el("ol", { class: "plan-steps" }, plan.steps.map((s) => el("li", {}, s.text))),
  ].flat(Infinity).filter((child) => child != null));
  renderLocal();
  updatePowerSubmit();
}

function updatePowerSubmit() {
  const acked = !needsAck(pending && pending.plan)
    || ($("power-notified")?.checked && $("power-checkpoint")?.checked);
  const ready = pending && !pending.submitting && pending.plan && !activeBlockers(pending.plan).length && acked
    && $("power-confirm").value.trim() === pending.node
    && $("power-reason").value.trim().length >= 4;
  $("power-submit").disabled = !ready;
  if (!pending || !pending.plan) return;
  const todo = needsAck(pending.plan) ? [
    { text: "勾選「已通知相關使用者」", done: !!$("power-notified")?.checked },
    { text: "勾選「已確認訓練 checkpoint」", done: !!$("power-checkpoint")?.checked },
  ] : [];
  todo.push({ text: "填寫原因（至少 4 個字）", done: $("power-reason").value.trim().length >= 4 },
    { text: `輸入 ${pending.node} 確認`, done: $("power-confirm").value.trim() === pending.node });
  const acknowledged = localData(pending.plan).filter(isAcked).length;
  if (acknowledged) todo.unshift({ text: `已知悉 ${acknowledged} 個工作的暫存資料會遺失`, done: true });
  // The dry-run walks through the flow; say up front where the real run would stop.
  const work = pending.plan.work || {};
  const stops = remainingStops(pending.plan);
  const note = isLive(pending.plan.mode) ? null
    : stops.length ? `⚠️ 模擬會停在「前置檢查」：實際執行時有 ${stops.length} 個工作會擋下重啟`
    : (work.pdb_blocked || []).length ? `⚠️ 模擬會停在「drain」：${work.pdb_blocked.length} 個工作的 PDB 目前不允許中斷`
    : null;
  renderPowerMode(pending.node, pending.plan.mode, activeBlockers(pending.plan).length > 0);
  verdictFor("power-summary", { ...pending.plan, blockers: activeBlockers(pending.plan) },
    ACTION_LABEL[pending.action], todo, $("power-submit").textContent, note);
}

async function submitPower(event) {
  event.preventDefault();
  if (!pending?.plan || pending.submitting || $("power-submit").disabled) return;
  const request = pending;
  request.submitting = true;
  const { node, action, plan } = pending;
  $("power-submit").disabled = true;
  const res = await api(`/api/nodes/${encodeURIComponent(node)}/power`, {
    json: {
      action,
      review_id: plan.live?.review_id,
      confirm: $("power-confirm").value.trim(),
      reason: $("power-reason").value.trim(),
      checkpoint: Boolean($("power-checkpoint")?.checked),
      notified: Boolean($("power-notified")?.checked),
      // System Pods with scratch data are not user work, but were reviewed in the same dialog.
      approved_workload_uids: [...new Set([...affectedWork(plan).map((w) => w.uid), ...pending.acked])],
      acknowledged_local_data_uids: [...pending.acked],
    },
  });
  if (request !== pending) { pollOperations(); return; }
  request.submitting = false;
  if (res.ok) {
    opsByNode[node] = res.body;
    if (action === "reboot" && res.body.status !== "running") notifyReboot(res.body);
    $("power-dialog").close();
    pending = null;
    if (action !== "reboot") toast(`已開始模擬${ACTION_LABEL[action]} ${node}`, "ok");
    renderNodes(state.report);
    pollOperations();
    loadAudit();
    return;
  }
  if (!res.status || res.status >= 500) {
    request.submitting = true;
    $("power-error").textContent = "連線中斷，送出結果未知。請關閉視窗並核對任務，切勿重送。";
    pollOperations();
    return;
  }
  if (res.body && res.body.plan) { pending.acked.clear(); renderPlan(res.body.plan); }
  $("power-error").textContent = errorText(res.body, res.status);
  updatePowerSubmit();
  loadAudit();
}

// --- GPU and idle notebooks ---

const VERDICT = {
  likely_idle: ["warning", "可能閒置"],
  active: ["healthy", "使用中"],
  too_new: ["info", "剛啟動"],
  unknown: ["unknown", "沒有 CPU 資料"],
};
const nbLive = () => notebooks && notebooks.mode === "executor";
const nbKey = (ns, name) => `${ns}/${name}`;
const fmtCores = (v) => (v === null || v === undefined ? "—" : v < 0.01 ? v.toFixed(4) : v.toFixed(2));

function fmtHours(h) {
  if (h === null || h === undefined) return "—";
  return h >= 48 ? `${Math.floor(h / 24)} 天` : `${Math.round(h)} 小時`;
}

// The newest operation per notebook; operations come newest first.
function nbOps() {
  const latest = {};
  for (const op of (notebooks && notebooks.operations) || []) if (!latest[op.target]) latest[op.target] = op;
  return latest;
}

async function loadNotebooks() {
  clearTimeout(nbTimer);
  if (!isAdmin()) return;
  const before = nbOps();
  const res = await api("/api/notebooks");
  if (!isAdmin()) return;
  if (res.ok && res.body) {
    notebooks = res.body;
    const after = nbOps();
    for (const [target, op] of Object.entries(after)) {
      if (op.status !== "running" && before[target] && before[target].status === "running") {
        notebookResult(target, op);
        loadAudit();
      }
    }
    renderNotebooks();
  } else {
    notebooks = { ...notebooks, loadFailed: true };
    renderNotebooks();
  }
  const running = Object.values(nbOps()).some((op) => op.status === "running");
  nbTimer = setTimeout(loadNotebooks, running ? 1000 : 60000);
}

// A dialog the admin has to close, so the outcome of a stop is not missed like a toast.
function showResult(tone, title, lines) {
  $("result-title").textContent = title;
  $("result-body").replaceChildren(el("div", { class: `verdict result ${tone}` },
    el("ul", {}, lines.filter(Boolean).map((t) => el("li", {}, t)))));
  if (!$("result-dialog").open) $("result-dialog").showModal();
}

function notebookResult(target, op) {
  if (op.mode !== "executor") {
    showResult(op.status === "succeeded" ? "ok" : "crit", `模擬停止 ${target}：${OP_STATUS[op.status]}`,
      [op.result, "這是模擬，沒有真的停止 Notebook。"]);
  } else if (op.status === "succeeded") {
    showResult("ok", `✅ 已停止 ${target}`, [
      op.result,
      "Notebook 設定和資料（PVC）都保留；使用者在 Kubeflow 按「啟動」就能恢復。",
      "清單每 5 分鐘更新（也可以按「立即刷新」），這一列會在下一次更新後消失。",
    ]);
  } else {
    showResult("crit", `⚠️ 停止 ${target} 沒有完成`, [op.result, "詳細經過在操作紀錄；Notebook 可能還在執行。"]);
  }
}

// "立即刷新": the collector (root) rebuilds the list; wait until a newer one appears.
async function refreshNotebooks() {
  const button = $("nb-refresh");
  const status = $("nb-refresh-status");
  button.disabled = true;
  button.textContent = "刷新中…";
  status.textContent = "";
  const res = await api("/api/notebooks/refresh", { json: {} });
  if (!res.ok) {
    button.disabled = false;
    button.textContent = "立即刷新";
    status.textContent = res.status === 429 ? "剛刷新過，30 秒後再試" : errorText(res.body, res.status);
    return;
  }
  const since = res.body.generated_at;
  const deadline = Date.now() + 90000;
  status.textContent = "已通知收集器，通常幾秒到 30 秒內完成…";
  const wait = async () => {
    await loadNotebooks();
    const now = notebooks && notebooks.snapshot && notebooks.snapshot.generated_at;
    if (now && now !== since) {
      button.disabled = false;
      button.textContent = "立即刷新";
      status.textContent = `已更新（${fmtTime(now)}）`;
      return;
    }
    if (Date.now() > deadline) {
      button.disabled = false;
      button.textContent = "立即刷新";
      status.textContent = "收集器還沒更新清單，請稍後再看";
      return;
    }
    setTimeout(wait, 2000);
  };
  setTimeout(wait, 2000);
}

function nbStatus(text, tone) {
  const box = $("gpu-status");
  box.className = `gpu-status ${tone || ""}`;
  box.textContent = text || "";
}

function renderNotebooks() {
  updateGpuFans();
  if (!admin || !notebooks) return;
  const shortcut = $("gpu-summary");
  if (notebooks.loadFailed) {
    shortcut.textContent = "清單更新失敗";
    nbStatus("無法更新 Notebook 清單，請稍後再試。", "warn");
    $("gpu-hint").textContent = "";
    $("gpu-nodes").replaceChildren();
    $("gpu-notes").textContent = "";
    $("nb-rows").replaceChildren();
    return;
  }
  shortcut.textContent = "尚無 Notebook 清單";
  const snap = notebooks.snapshot;
  const rows = $("nb-rows");
  const emptyRow = (text) => el("tr", { class: "empty-row" }, el("td", { colspan: "6" }, text));
  $("gpu-nodes").replaceChildren();
  $("gpu-notes").textContent = "";
  if (!notebooks.configured) {
    $("gpu-hint").textContent = "";
    nbStatus("這個網頁服務沒有接收集器（serve --state-dir），沒有 Notebook 清單。", "warn");
    rows.replaceChildren(emptyRow("沒有資料"));
    return;
  }
  if (!snap) {
    $("gpu-hint").textContent = "";
    nbStatus("收集器還沒有產生清單。更新收集器後，約一分鐘內會出現。", "warn");
    rows.replaceChildren(emptyRow("沒有資料"));
    return;
  }
  const summary = snap.summary || {};
  const counts = `可能閒置 ${summary.likely_idle || 0} 個 · 占用 ${snap.idle_gpus || 0} 張 GPU`;
  shortcut.textContent = snap.error ? "清單更新失敗" : notebooks.stale ? "清單已過期" : counts;
  $("gpu-hint").textContent = counts + " · "
    + `清單更新於 ${fmtTime(snap.generated_at)}（${ago(snap.generated_at)}，每 5 分鐘）`;
  const problems = [];
  if (snap.error) problems.push(`最近一次更新失敗：${snap.error}`);
  if (notebooks.stale) problems.push("清單超過 30 分鐘沒有更新，暫時不能停止 Notebook。");
  for (const w of snap.warnings || []) problems.push(w);
  if (problems.length) nbStatus(problems.join(" "), snap.error || notebooks.stale ? "crit" : "warn");
  else nbStatus(nbLive() ? "" : "停止 Notebook 目前是模擬模式：只演練流程，不會真的停止。", "info");
  if (notebooks.mode_note) nbStatus(`${$("gpu-status").textContent} ${notebooks.mode_note}`.trim(), "warn");

  $("gpu-nodes").replaceChildren(...(snap.gpu_nodes || []).map((n) => el("div", { class: "gpu-node" },
    el("b", {}, n.node),
    el("span", { class: `value ${n.free ? "free" : "full"}` }, `剩 ${n.free} 張`),
    el("div", { class: "sub" }, `共 ${n.allocatable} 張，已被占用 ${n.allocated} 張`))));
  const t = snap.thresholds || {};
  $("gpu-notes").textContent = `「可能閒置」：${snap.window_hours} 小時內 CPU 平均低於 ${t.cpu_avg_cores} 核且最高低於 ${t.cpu_peak_cores} 核。`
    + (snap.notes || []).join(" ");

  const ops = nbOps();
  const busy = Object.values(ops).some((op) => op.status === "running");
  const list = (snap.notebooks || []).filter((r) => !$("only-idle").checked || r.verdict === "likely_idle");
  if (!list.length) { rows.replaceChildren(emptyRow($("only-idle").checked ? "沒有可能閒置的 Notebook。" : "目前沒有執行中的 Notebook。")); return; }
  // One group per Node, GPU Nodes first; rows keep the snapshot's order (idle first) inside a group.
  const gpu = new Map((snap.gpu_nodes || []).map((n) => [n.node, n]));
  const groups = new Map();
  for (const r of list) {
    const key = r.node || "";
    if (!groups.has(key)) groups.set(key, []);
    groups.get(key).push(r);
  }
  const order = [...groups.keys()].sort((a, b) => (gpu.has(b) - gpu.has(a)) || (!a - !b) || a.localeCompare(b));
  rows.replaceChildren(...order.flatMap((key) => {
    const members = groups.get(key);
    const g = gpu.get(key);
    const idle = members.filter((r) => r.verdict === "likely_idle").length;
    const facts = [`${members.length} 個 Notebook`];
    if (idle) facts.push(`可能閒置 ${idle} 個`);
    if (g) facts.push(`GPU 剩 ${g.free}／${g.allocatable} 張`);
    const head = el("tr", { class: "nb-group" }, el("th", { colspan: "6", scope: "rowgroup" },
      el("b", {}, key || "尚未排程"), el("span", {}, facts.join(" · "))));
    return [head, ...members.map(notebookRow)];
  }));

  function notebookRow(r) {
    const [tone, label] = VERDICT[r.verdict] || ["unknown", r.verdict];
    const op = ops[nbKey(r.namespace, r.notebook)];
    // Stopped after this list was made: the row stays until the next refresh (≤10 minutes).
    const stopped = op && op.status === "succeeded" && op.finished_at > snap.generated_at;
    const stop = el("button", { type: "button", class: "warn-btn" }, stopped ? "已停止" : "停止…");
    stop.disabled = stopped || busy || notebooks.stale;
    stop.title = stopped ? "已停止；下一次清單更新後會從清單移除" : notebooks.stale ? "清單太舊" : busy ? "一次只停一個" : "";
    stop.addEventListener("click", () => openNotebookDialog(r.namespace, r.notebook));
    const opText = op && (op.status === "running" ? `停止中（${op.mode === "executor" ? "實際" : "模擬"}）…`
      : `${OP_STATUS[op.status]}：${op.result}`);
    return el("tr", {},
      el("td", {}, el("span", { class: "nb-ns" }, r.namespace),
        el("span", { class: "nb-name" }, r.notebook), r.kind === "vm" ? el("span", { class: "kind" }, "VM") : null),
      el("td", {}, el("span", { class: `pill ${tone}` }, label), el("span", { class: "evidence" }, r.evidence)),
      el("td", { class: "num", "data-label": "GPU" }, r.gpus ? `${r.gpus} 張` : "—"),
      el("td", { class: "num", "data-label": "已跑" }, fmtHours(r.running_hours)),
      el("td", { class: "num", "data-label": "CPU 平均／最高" }, `${fmtCores(r.cpu_avg_cores)}／${fmtCores(r.cpu_peak_cores)} 核`),
      el("td", { class: "act" }, stop, opText ? el("span", { class: `nb-op ${op.status}` }, opText) : null));
  }
}

async function openNotebookDialog(namespace, name) {
  if (workloadEnabled() && admin.executor.workload_namespaces.includes(namespace)) {
    return openWorkloads("", "Notebook " + namespace + "/" + name);
  }
  nbPending = { namespace, name, plan: null };
  $("nb-title").textContent = `停止 Notebook ${namespace}/${name}`;
  renderNotebookMode(notebooks && notebooks.mode);
  $("nb-name").textContent = name;
  $("nb-plan").replaceChildren();
  renderVerdict("nb-summary", { tone: "pending", title: "檢查中…", detail: "正在確認這個 Notebook 能不能停止。" });
  $("nb-reason").value = "";
  $("nb-confirm").value = "";
  $("nb-notified").checked = false;
  $("nb-error").textContent = "";
  updateNotebookSubmit();
  $("nb-dialog").showModal();
  const res = await api(`/api/notebooks/plan?namespace=${encodeURIComponent(namespace)}&notebook=${encodeURIComponent(name)}`);
  if (!nbPending || nbPending.namespace !== namespace || nbPending.name !== name) return;
  if (!res.ok) {
    renderVerdict("nb-summary", { tone: "crit", title: "⛔ 無法檢查", detail: errorText(res.body, res.status) });
    return;
  }
  renderNotebookPlan(res.body);
}

function renderNotebookMode(mode) {
  const live = mode === "executor";
  const box = $("nb-mode");
  box.className = live ? "live-warning" : "hint";
  box.textContent = live
    ? "⚠️ 實際執行：Notebook 的 Pod 會被刪除，使用者正在跑的程式會中斷。"
    : "模擬模式（dry-run）：只檢查條件並演練流程，不會對 Kubernetes 送出任何指令。";
  $("nb-submit").textContent = live ? "停止 Notebook" : "開始模擬停止";
}

function renderNotebookPlan(plan) {
  nbPending.plan = plan;
  renderNotebookMode(plan.mode);
  const list = (items, cls) => el("ul", { class: `plan-list ${cls}` }, items.map((i) => el("li", {}, i.text || i)));
  const row = plan.row;
  $("nb-plan").replaceChildren(...[
    plan.blockers.length ? [el("h4", {}, "⛔ 阻擋原因"), list(plan.blockers, "blockers")] : [],
    row ? el("p", { class: "hint" }, `${row.node || "?"} · GPU ${row.gpus} 張 · 已跑 ${fmtHours(row.running_hours)} · ${row.evidence}`) : [],
    plan.warnings.length ? [el("h4", {}, "⚠️ 注意事項"), list(plan.warnings, "warnings")] : [],
    el("h4", {}, "會發生什麼"),
    list(plan.effects, "work"),
    el("h4", {}, plan.mode === "executor" ? "執行流程" : "實際執行時的流程"),
    el("ol", { class: "plan-steps" }, plan.steps.map((s) => el("li", {}, s.text))),
  ].flat(Infinity));
  updateNotebookSubmit();
}

function updateNotebookSubmit() {
  const ready = nbPending && nbPending.plan && !nbPending.plan.blockers.length
    && $("nb-notified").checked
    && $("nb-confirm").value.trim() === nbPending.name
    && $("nb-reason").value.trim().length >= 4;
  $("nb-submit").disabled = !ready;
  if (!nbPending || !nbPending.plan) return;
  verdictFor("nb-summary", nbPending.plan, "停止", [
    { text: "填寫原因（至少 4 個字）", done: $("nb-reason").value.trim().length >= 4 },
    { text: "勾選「已通知這個 Notebook 的使用者」", done: $("nb-notified").checked },
    { text: `輸入 ${nbPending.name} 確認`, done: $("nb-confirm").value.trim() === nbPending.name },
  ], $("nb-submit").textContent);
}

async function submitNotebook(event) {
  event.preventDefault();
  if (!nbPending) return;
  const { namespace, name } = nbPending;
  $("nb-submit").disabled = true;
  const res = await api("/api/notebooks/stop", {
    json: {
      namespace,
      notebook: name,
      confirm: $("nb-confirm").value.trim(),
      reason: $("nb-reason").value.trim(),
      notified: $("nb-notified").checked,
    },
  });
  if (res.ok) {
    $("nb-dialog").close();
    nbPending = null;
    toast(res.body.mode === "executor" ? `已開始停止 ${namespace}/${name}` : `已開始模擬停止 ${namespace}/${name}`, "ok");
    loadNotebooks();
    loadAudit();
    return;
  }
  if (res.body && res.body.plan) renderNotebookPlan(res.body.plan);
  $("nb-error").textContent = errorText(res.body, res.status);
  updateNotebookSubmit();
  loadAudit();
}

// --- Admin data: overview, operations, audit, cluster tools ---

async function loadAdmin() {
  if (adminLoading || Date.now() - adminFailedAt < 60000) return;
  adminLoading = true;
  const res = await api("/api/admin");
  adminLoading = false;
  if (!res.ok) {
    if (!adminFailedAt) toast(`無法載入管理功能：${errorText(res.body, res.status)}（監控不受影響）`, "error");
    adminFailedAt = Date.now();
    return;
  }
  adminFailedAt = 0;
  admin = res.body;
  if ($("work-launch")) {
    $("work-launch").hidden = !workloadEnabled();
    if (workloadEnabled()) $("work-launch").replaceChildren(workloadButton(""));
  }
  renderMode();
  renderTools();
  renderNodes(state.report);
  if (ai && ai.prompt) renderAiBody(ai);
  pollOperations();
  loadNotebooks();
  loadAudit();
}

async function pollOperations() {
  clearTimeout(opsTimer);
  if (!isAdmin()) return;
  const version = ++pollVersion;
  const res = await api("/api/operations", { signal: AbortSignal.timeout(12000) });
  if (version !== pollVersion || !isAdmin()) return;
  if (res.ok && Array.isArray(res.body)) {
    const latest = {};
    for (const op of res.body) if (!latest[op.node]) latest[op.node] = op;
    const finished = Object.values(latest).filter((op) =>
      op.status !== "running" && opsByNode[op.node]?.id === op.id && opsByNode[op.node].status === "running");
    opsByNode = latest;
    operationsOffline = false;
    const history = new Map(res.body.filter(o => o.action === "reboot" && o.status !== "running").map(o => [o.id, o]));
    const changed = history.size !== rebootLog.size || [...history.values()].some(op => {
      const previous = rebootLog.get(op.id);
      return previous?.status !== op.status || previous?.resolved?.at !== op.resolved?.at;
    });
    rebootLog = history;
    for (const op of finished) {
      if (op.action === "reboot") notifyReboot(op);
      else toast(`${op.action_label} ${op.node}（${modeTag(op.mode)}）${OP_STATUS[op.status]}`, op.status === "succeeded" ? "ok" : "error");
    }
    if (finished.length || changed) loadAudit();
  } else operationsOffline = true;
  if (state) renderNodes(state.report);
  const running = Object.values(opsByNode).some((op) => op.status === "running");
  opsTimer = setTimeout(pollOperations, !res.ok ? 3000 : running ? 1000 : 15000);
}

const TOOL_ACCESS = { read: "只讀，不會修改", confirm: "修復前會先問你" };

const AUDIT_EVENT = {
  terminal_query: r => "終端機查詢 · " + r.action,
  terminal_open: r => `開啟 ${r.mode} · ${r.login} ${r.target || ""}`,
  terminal_close: r => `關閉 ${r.mode} · ${r.login} · ${r.result}`,
  bmc_open: () => "開啟 BMC",
  power_started: (r) => `開始${ACTION_LABEL[r.action] || r.action}（${r.mode}）`,
  power_finished: (r) => `${ACTION_LABEL[r.action] || r.action}（${r.mode}）${OP_STATUS[r.result] || r.result}`,
  power_rejected: (r) => `${ACTION_LABEL[r.action] || r.action} 被前置檢查阻擋`,
  host_check: (r) => `檢查主機${r.result === "ok" ? "" : "失敗"}`,
  maintenance_resume: (r) => `清除維護紀錄${r.result === "ok" ? "" : "失敗"}`,
  ai_session: (r) => `建立 OpenCode 工作階段：${r.title || r.skill}`,
  workload_stop: (r) => r.result === "blocked" ? "停止工作被阻擋" : "開始停止工作",
  workload_stop_finished: (r) => "停止工作" + (OP_STATUS[r.result] || "結果未知") +
    " · 已停止 " + ((r.stopped || []).join("、") || "0 項") + (r.current ? " · 待核對 " + r.current : ""),
  notebook_stop_started: (r) => `開始停止 Notebook（${r.mode}）`,
  notebook_stop_finished: (r) => `停止 Notebook（${r.mode}）${OP_STATUS[r.result] || r.result}`,
  notebook_stop_rejected: () => "停止 Notebook 被前置檢查阻擋",
};

async function loadAudit() {
  if (!isAdmin()) return;
  const res = await api("/api/audit");
  if (!isAdmin()) return;
  const list = $("audit");
  $("audit-panel").hidden = false;
  if (admin && !admin.audit.persistent) $("audit-hint").textContent = "未設定 --audit-log：紀錄只存在記憶體，服務重啟後消失。";
  else if (admin && admin.audit.error) $("audit-hint").textContent = `紀錄寫入失敗：${admin.audit.error}`;
  if (!res.ok || !Array.isArray(res.body)) { list.replaceChildren(el("li", { class: "empty" }, "無法讀取操作紀錄。")); return; }
  // The executor can finish while the web service is down, without a power_finished audit entry.
  const rows = res.body.slice();
  const logged = new Set(rows.filter(r => r.event === "power_finished").map(r => r.op_id));
  for (const op of rebootLog.values()) {
    if (!logged.has(op.id)) rows.push({ event: "power_finished", fromHistory: true, op_id: op.id, at: op.finished_at,
      node: op.node, user: op.user, action: op.action, mode: op.mode, result: op.status });
  }
  rows.sort((a, b) => Date.parse(b.at) - Date.parse(a.at));
  if (!rows.length) { list.replaceChildren(el("li", { class: "empty" }, "還沒有操作。")); return; }
  list.replaceChildren(...rows.slice(0, 50).map((r) => {
    const label = (AUDIT_EVENT[r.event] || (() => r.event))(r) + (r.fromHistory ? " · 來自任務歷史" : "");
    const bad = ["failed", "blocked", "prompt_not_sent"].includes(r.result);
    const op = r.event === "power_finished" && rebootLog.get(r.op_id);
    const title = el("span", { class: bad ? "new" : "" }, `${r.node || r.target ? `${r.node || r.target}：` : ""}${label}`);
    return el("li", {},
      el("time", {}, `${fmtTime(r.at)} · ${r.user || "?"}`),
      op ? el("details", { class: "reboot-record", id: "record-" + op.id, open: $("record-" + op.id)?.open },
        el("summary", {}, title), rebootDetails(op)) : title,
      r.reason ? el("div", { class: "conf" }, `原因：${r.reason}`) : null,
      r.detail && bad && !op ? el("div", { class: "conf" }, r.detail) : null);
  }));
}

function toolCard(tool) {
  const inputs = tool.params.map((p) => {
    const input = el("input", { type: "text", name: p.name, maxlength: "253", autocomplete: "off", spellcheck: "false", required: p.required });
    return el("label", { class: "field" }, p.label, input);
  });
  const note = el("input", { type: "text", maxlength: "300", placeholder: "補充說明（選填）", "aria-label": "補充說明" });
  const result = el("div", { class: "tool-result" });
  const start = el("button", { type: "button", class: "primary" }, "在 OpenCode 開始");
  const copy = el("button", { type: "button" }, "複製提示");
  const badge = tool.available === true ? ["ok", "已載入"] : tool.available === false ? ["crit", "OpenCode 未載入"] : ["unknown", "無法確認"];
  start.disabled = !admin.opencode.api || tool.available === false;
  start.title = start.disabled ? (tool.available === false ? "OpenCode 沒有這個 skill" : admin.opencode.error || "") : "";
  const payload = () => ({
    kind: "tool",
    tool: tool.id,
    note: note.value,
    params: Object.fromEntries(inputs.map((label) => [label.querySelector("input").name, label.querySelector("input").value.trim()])),
  });
  start.addEventListener("click", async () => {
    start.disabled = true;
    result.replaceChildren(el("span", { class: "hint" }, "建立中…"));
    const res = await api("/api/opencode/session", { json: payload() });
    start.disabled = false;
    if (!res.ok) { result.replaceChildren(el("p", { class: "form-error" }, errorText(res.body, res.status))); return; }
    result.replaceChildren(
      el("a", { href: res.body.url, target: "_blank", rel: "noopener noreferrer", class: "button-link" }, "開啟工作階段 ↗"),
      ...(res.body.prompt_sent ? [] : [el("p", { class: "form-error" }, `提示沒有送出：${res.body.warning}`)]));
    toast(`已建立「${tool.title}」工作階段`, "ok");
    loadAudit();
  });
  copy.addEventListener("click", async () => {
    const res = await api("/api/opencode/prompt", { json: payload() });
    if (!res.ok) { result.replaceChildren(el("p", { class: "form-error" }, errorText(res.body, res.status))); return; }
    result.replaceChildren();
    copyText(res.body.prompt, copy, "複製提示");
  });
  const access = TOOL_ACCESS[tool.access];
  return el("article", { class: "tool" },
    el("div", { class: "card-head" }, el("h3", {}, tool.title), el("span", { class: `pill ${badge[0] === "crit" ? "critical" : badge[0] === "ok" ? "healthy" : "unknown"}` }, badge[1])),
    el("p", { class: "tool-desc" }, tool.description),
    el("div", { class: "tool-tags" },
      ...(access ? [el("span", { class: `tag ${tool.access}` }, access)] : []),
      el("code", { title: "OpenCode skill" }, tool.skill)),
    ...(tool.steps && tool.steps.length ? [
      el("h4", { class: "tool-label" }, "AI 會做什麼"),
      el("ol", { class: "tool-steps" }, tool.steps.map((s) => el("li", {}, s))),
    ] : []),
    ...(tool.output ? [el("p", { class: "tool-output" }, el("b", {}, "你會拿到："), tool.output)] : []),
    el("div", { class: "tool-form" },
      inputs, note,
      el("div", { class: "handoff-actions" }, start, copy),
      result));
}

function showAdminView(view) {
  if (!admin || !isAdmin()) return;
  const drawer = $("admin-drawer");
  for (const button of drawer.querySelectorAll("[data-view]")) {
    const active = button.dataset.view === view;
    button.setAttribute("aria-pressed", String(active));
    $(button.getAttribute("aria-controls")).hidden = !active;
  }
  if (!drawer.open) {
    drawer.append($("toast"));
    drawer.showModal();
    $(view + "-view").focus();
  }
}

function initAdminDrawer() {
  const drawer = $("admin-drawer");
  for (const button of $("admin-shortcuts").querySelectorAll("button")) {
    button.prepend(icon(button.dataset.view === "gpu" ? "chip" : "wrench"));
    button.append(icon("arrow"));
  }
  for (const button of document.querySelectorAll("#admin-shortcuts [data-view], #admin-drawer [data-view]")) {
    button.addEventListener("click", () => showAdminView(button.dataset.view));
  }
  $("drawer-close").addEventListener("click", () => drawer.close());
  drawer.addEventListener("click", event => {
    if (event.target === drawer && event.clientX < drawer.getBoundingClientRect().left) drawer.close();
  });
  drawer.addEventListener("close", () => {
    if (!drawer.open) document.body.append($("toast"));
  });
}

function renderTools() {
  $("admin-shortcuts").hidden = !admin;
  if (!admin) {
    $("admin-drawer").close();
    $("tools").replaceChildren();
    $("nb-rows").replaceChildren();
    $("gpu-nodes").replaceChildren();
    $("gpu-summary").textContent = "正在讀取清單…";
    for (const id of ["gpu-hint", "gpu-notes", "gpu-status", "nb-refresh-status", "tools-hint", "tools-summary"]) {
      $(id).textContent = "";
    }
    return;
  }
  $("tools-summary").textContent = `${admin.tools.length} 項工具 · ${admin.opencode.api ? "OpenCode" : "複製提示"}`;
  $("tools-hint").textContent = admin.opencode.api
    ? "按下後在 OpenCode 建立新的工作階段並載入對應 skill；修復一律需要你在 OpenCode 確認。"
    : `OpenCode API 未啟用（${admin.opencode.error || "未設定"}），可用「複製提示」貼到 OpenCode。`;
  $("tools").replaceChildren(...admin.tools.map(toolCard));
}

// Everything past the basic facts, for admins only. Folded so all nodes fit on one screen;
// re-renders keep it open, and it opens by itself for the AI panel.
function cardMore(node) {
  if (!isAdmin()) return null;
  const id = "more-" + node.name;
  const aiHere = ai && ai.node === node.name;
  const count = node.findings.length;
  return el("details", { class: "card-more", id, open: $(id)?.open || aiHere },
    el("summary", {}, "管理與詳細資訊", count ? el("span", { class: "conf" }, ` · ${count} 項發現`) : null),
    findingList(node.findings),
    diagnosis(node.suspected_causes, node.recommendations, node.handoff),
    actionBar(node),
    nodeTools(node),
    aiHere ? ai.el : null);
}

function nodeCard(node) {
  const gpu = node.gpu;
  const usage = node.resources.usage || {};
  const alloc = node.resources.allocatable || {};
  const facts = el("dl", { class: "facts" },
    el("dt", {}, "Ready"), el("dd", {}, node.ready || "?"),
    el("dt", {}, "排程"), el("dd", {}, node.unschedulable ? "cordon（不可排程）" : "可排程"),
    gpu.gpu_node ? [
      el("dt", {}, "GPU"),
      el("dd", {},
        `可分配 ${gpu.allocatable ?? "?"} / 容量 ${gpu.capacity ?? "?"} / 預期 ${gpu.expected ?? "未設定"}`,
        gpu.stale ? el("span", { class: "tag" }, "舊值") : null),
      el("dt", {}, "Device plugin"), el("dd", {}, pluginText(gpu)),
    ] : null,
    usage.available
      ? [usageRow("CPU", usage.cpu_ratio, `${alloc.cpu ?? "?"} 核`),
         usageRow("記憶體", usage.memory_ratio, fmtMemory(alloc.memory))]
      : [el("dt", {}, "用量"), el("dd", {}, "無 metrics 資料")]);
  const worst = node.findings.find((f) => f.severity === "critical") || node.findings.find((f) => f.severity === "warning");
  const card = el("article", { class: `card ${node.status}`, "data-node": node.name },
    el("div", { class: "card-head" },
      el("h3", {}, node.name, node.roles.length ? el("span", { class: "roles" }, node.roles.join(", ")) : null),
      el("span", { class: `pill ${node.status}` }, STATUS[node.status])),
    worst ? el("p", { class: `headline ${worst.severity}` }, worst.message) : null,
    opLine(node),
    facts,
    cardMore(node));
  if (previousStatuses[node.name] && previousStatuses[node.name] !== node.status) card.classList.add("flash");
  return card;
}

function renderNodes(report) {
  const container = $("nodes");
  const clusterBox = $("cluster-findings");
  clusterBox.replaceChildren();
  if (!report || report.error) {
    container.replaceChildren(el("p", { class: "empty" }, report ? "健診無法執行，沒有節點資料。" : "等待第一次健診…"));
    return;
  }
  if (report.cluster_findings.length) {
    clusterBox.append(el("article", { class: "card critical cluster" },
      el("div", { class: "card-head" }, el("h3", {}, "叢集層級"), el("span", { class: "pill critical" }, STATUS.critical)),
      findingList(report.cluster_findings),
      diagnosis(report.cluster_suspected_causes, report.cluster_recommendations, null)));
  }
  const onlyProblems = $("only-problems").checked;
  const nodes = [...report.nodes]
    .filter((n) => !onlyProblems || n.status !== "healthy")
    .sort((a, b) => ORDER[a.status] - ORDER[b.status] || a.name.localeCompare(b.name));
  container.replaceChildren(...(nodes.length ? nodes.map(nodeCard) : [el("p", { class: "empty" }, "沒有符合條件的節點。")]));
  previousStatuses = Object.fromEntries(report.nodes.map((n) => [n.name, n.status]));
}

function renderEvents(events) {
  const list = $("events");
  if (!events.length) {
    list.replaceChildren(el("li", { class: "empty" }, "目前沒有變化。"));
    return;
  }
  list.replaceChildren(...events.slice(0, 100).map((e) =>
    el("li", {}, el("time", {}, fmtTime(e.at)), el("span", { class: e.kind }, e.text))));
}

function renderGaps(report) {
  const gaps = report && !report.error ? report.data_gaps : [];
  $("gaps-panel").hidden = !gaps.length;
  $("gaps").replaceChildren(...gaps.map((g) =>
    el("li", {}, el("code", {}, g.source), `：${g.reason}`, g.detail ? `（${g.detail}）` : "")));
}

function renderClock() {
  if (!state || !state.report) return;
  $("updated").textContent = `更新於 ${fmtTime(state.report.generated_at)}（${ago(state.report.generated_at)}）`;
  if (state.checking) {
    $("next").textContent = "檢查中…";
  } else if (state.next_check_at) {
    const seconds = Math.max(0, Math.round((new Date(state.next_check_at).getTime() - Date.now()) / 1000));
    $("next").textContent = `下次檢查 ${seconds} 秒後（每 ${state.interval_seconds} 秒）`;
  }
}

function renderConnection() {
  updateGpuFans();
  const dot = $("conn");
  dot.className = `conn ${!connected ? "off" : state && state.checking ? "busy" : "on"}`;
  $("conn-text").textContent = connected ? "即時更新中" : "連線中斷，重新連線中…";
  renderAccount();
  $("check-now").disabled = !connected || (state && state.checking);
}

// Basic auth has no logout; nginx re-challenges on /?as=... so the browser stores the other login.
function renderAccount() {
  const viewer = state && state.viewer;
  const box = $("account");
  if (!viewer || !viewer.user) { box.hidden = true; return; }
  box.hidden = false;
  $("account-name").textContent = `${viewer.user}${viewer.is_admin ? "（管理者）" : "（團隊，唯讀）"}`;
  const link = $("switch-account");
  link.href = viewer.is_admin ? "/?as=team" : "/?as=admin";
  link.textContent = viewer.is_admin ? "切換為團隊帳號" : "切換為管理者";
  link.title = "會跳出登入視窗，輸入另一組帳號密碼";
}

function renderMode() {
  const liveReboot = admin && admin.power_modes && isLive(admin.power_modes.reboot);
  $("mode-label").textContent = !isAdmin() ? "唯讀 · 不執行修復"
    : liveReboot ? "管理者 · 重啟會實際執行（SSH）；開機／關機為模擬"
    : "管理者 · 電源操作為模擬（dry-run）";
  if (isAdmin() && !admin) loadAdmin();
  if (!isAdmin() && admin) {
    nodeConsole.closeAll();
    admin = null;
    workView = null;
    $("work-dialog")?.close();
    $("work-body")?.replaceChildren();
    if ($("work-launch")) $("work-launch").hidden = true;
    rebootLog.clear();
    rebootNotices.clear();
    opsByNode = {};
    operationsOffline = false;
    ++pollVersion;
    clearTimeout(opsTimer);
    notebooks = null;
    clearTimeout(nbTimer);
    renderTools();
    renderNotebooks();
    $("audit-panel").hidden = true;
  }
}

function render() {
  if (!state) return;
  const report = state.report;
  renderMode();
  renderBanner(report);
  renderTiles(report);
  renderNodes(report);
  renderEvents(state.events);
  renderGaps(report);
  updateTracker();
  renderClock();
  renderConnection();
}

async function loadHistory() {
  try {
    const response = await fetch("/api/history", { cache: "no-store" });
    const rows = await response.json();
    const list = $("history");
    if (!Array.isArray(rows) || !rows.length) {
      list.replaceChildren(el("li", { class: "empty" }, "還沒有存檔的報告。"));
      return;
    }
    list.replaceChildren(...rows.map((r) =>
      el("li", {},
        el("time", {}, `${fmtTime(r.generated_at)} · ${r.mode} · ${r.scope}`),
        el("a", { href: `/api/report/${encodeURIComponent(r.report_id)}`, target: "_blank", rel: "noopener" }, r.report_id),
        " ", el("span", { class: `pill ${r.error ? "unknown" : r.overall_status}` }, STATUS[r.error ? "unknown" : r.overall_status]))));
  } catch (err) {
    $("history").replaceChildren(el("li", { class: "empty" }, "無法讀取歷史報告。"));
  }
}

function connect() {
  const source = new EventSource("/api/stream");
  source.addEventListener("open", () => { connected = true; renderConnection(); });
  source.addEventListener("state", (event) => {
    connected = true;
    state = JSON.parse(event.data);
    render();
  });
  // EventSource reconnects by itself; only reflect the state here.
  source.addEventListener("error", () => { connected = false; renderConnection(); });
}

async function checkNow() {
  const button = $("check-now");
  button.disabled = true;
  try {
    const response = await fetch("/api/check", { method: "POST", headers: { "X-Node-Health": "1" } });
    if (response.status === 429) button.textContent = "稍後再試";
  } finally {
    setTimeout(() => { button.textContent = "立即檢查"; renderConnection(); }, 3000);
  }
}

document.addEventListener("DOMContentLoaded", () => {
  initAdminDrawer();
  reducedMotion.addEventListener("change", updateGpuFans);
  document.addEventListener("visibilitychange", updateGpuFans);
  $("check-now").addEventListener("click", checkNow);
  $("only-problems").addEventListener("change", () => state && renderNodes(state.report));
  $("work-form")?.addEventListener("submit", event => event.preventDefault());
  $("work-close")?.addEventListener("click", () => $("work-dialog").close());
  $("work-dialog")?.addEventListener("close", () => {
    if ($("work-dialog").open) return;
    workView = null;
    $("work-body").replaceChildren();
  });
  $("power-form").addEventListener("submit", submitPower);
  $("power-cancel").addEventListener("click", () => { pending = null; $("power-dialog").close(); });
  $("power-dialog").addEventListener("close", () => { if (!$("power-dialog").open) pending = null; });
  $("power-reason").addEventListener("input", updatePowerSubmit);
  $("power-confirm").addEventListener("input", updatePowerSubmit);
  $("nb-form").addEventListener("submit", submitNotebook);
  $("nb-cancel").addEventListener("click", () => { nbPending = null; $("nb-dialog").close(); });
  $("nb-dialog").addEventListener("close", () => { nbPending = null; });
  for (const id of ["nb-reason", "nb-confirm", "nb-notified"]) $(id).addEventListener("input", updateNotebookSubmit);
  $("nb-refresh").addEventListener("click", refreshNotebooks);
  $("ack-form").addEventListener("submit", confirmAck);
  $("ack-check").addEventListener("change", () => { $("ack-confirm").disabled = !$("ack-check").checked; });
  $("ack-cancel").addEventListener("click", () => { ackItems = null; $("ack-dialog").close(); });
  $("resume-form").addEventListener("submit", submitResume);
  $("resume-reason").addEventListener("input", updateResume);
  $("resume-cancel").addEventListener("click", () => { resumePending = null; $("resume-dialog").close(); });
  $("resume-dialog").addEventListener("close", () => { resumePending = null; });
  $("nb-notified").addEventListener("change", updateNotebookSubmit);
  $("only-idle").addEventListener("change", renderNotebooks);
  window.addEventListener("online", pollOperations);
  connect();
  loadHistory();
  setInterval(renderClock, 1000);
  setInterval(loadHistory, 60000);
});
