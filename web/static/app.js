"use strict";
// Ecosuite Command Center, phase 0. Plain JS, no build step. Everything the nodes report is put in the page with
// textContent (never innerHTML), so a node cannot inject markup.

const $app = document.getElementById("app");
const state = { nodes: [], nodeId: null, job: null, history: [], dev: null, form: null, newNode: null, error: "" };

// ---------------------------------------------------------------- helpers
function h(tag, attrs, ...kids) {
  const el = document.createElement(tag);
  for (const [k, v] of Object.entries(attrs || {})) {
    if (k === "class") el.className = v;
    else if (k.startsWith("on")) el.addEventListener(k.slice(2), v);
    else if (v === true) el.setAttribute(k, "");
    else if (v !== false && v != null) el.setAttribute(k, v);
  }
  for (const kid of kids.flat()) if (kid != null && kid !== false) el.append(kid.nodeType ? kid : document.createTextNode(String(kid)));
  return el;
}

async function api(method, path, body) {
  const r = await fetch(path, { method, headers: body ? { "Content-Type": "application/json" } : {}, body: body ? JSON.stringify(body) : undefined });
  if (r.status === 401 && path !== "/api/login") { state.authed = false; state.nodes = []; render(); throw new Error("login required"); }
  const data = r.headers.get("Content-Type")?.includes("json") ? await r.json() : null;
  if (!r.ok) throw new Error(data?.error || r.statusText);
  return data;
}

function ago(t) {
  if (!t) return "never";
  const s = Math.round(Date.now() / 1000 - t);
  return s < 5 ? "just now" : s < 90 ? s + " s ago" : s < 5400 ? Math.round(s / 60) + " min ago" : Math.round(s / 3600) + " h ago";
}

function fmtValue(rd) {
  const v = rd.value;
  if (v === null || v === undefined) return ["—", rd.unit || ""];
  if (typeof v === "number") return [String(Math.round(v * 100) / 100), rd.unit === "C" || rd.unit === "F" ? "°" + rd.unit : rd.unit || ""];
  return [String(v), rd.unit || ""];
}

const node = () => state.nodes.find(n => n.id === state.nodeId);
const running = j => j && (j.state === "queued" || j.state === "running");

// ---------------------------------------------------------------- views
function loginView() {
  const pw = h("input", { type: "password", placeholder: "Password", autofocus: true });
  const err = h("div", { class: "err" });
  const go = async () => {
    try { await api("POST", "/api/login", { password: pw.value }); await refreshNodes(); render(); }
    catch (e) { err.textContent = e.message; }
  };
  pw.addEventListener("keydown", e => e.key === "Enter" && go());
  return h("div", { class: "card login" }, h("h2", {}, "Ecosuite Command Center"), pw, err, h("button", { class: "primary", onclick: go }, "Sign in"));
}

function sidebar() {
  const list = h("ul", { class: "nodes" }, state.nodes.map(n =>
    h("li", { class: n.id === state.nodeId ? "sel" : "", onclick: () => selectNode(n.id) },
      h("span", { class: "dot" + (n.online ? " on" : "") }), h("span", {}, n.name))));
  const add = state.newNode;
  return h("aside", {},
    h("div", { class: "card" }, h("h2", {}, "Nodes"), state.nodes.length ? list : h("div", { class: "muted" }, "No nodes yet."),
      h("div", { class: "actions" }, h("button", { onclick: addNode }, "Add node"))),
    add && h("div", { class: "card" }, h("h2", {}, "Token for " + add.name),
      h("div", { class: "muted" }, "Shown once. Run this on the node:"),
      h("div", { class: "token" }, `python3 agent.py --server ${location.origin} --token ${add.token}`),
      h("button", { onclick: () => { state.newNode = null; render(); } }, "Done")));
}

function scanForm() {
  const n = node(), info = n.info || {};
  const f = state.form = state.form || { mode: "rtu", port: "", baud: "9600", ip: "", tcp_port: "502", map: "auto", lo: "1", hi: "249", timeout_ms: "150" };
  const inp = (key, label, type = "text", extra = {}) => h("label", {}, label, h("input", { type, value: f[key], oninput: e => { f[key] = e.target.value; }, ...extra }));
  const sel = (key, label, opts) => h("label", {}, label, h("select", { onchange: e => { f[key] = e.target.value; if (key === "mode") render(); } },
    opts.map(([v, t]) => h("option", { value: v, selected: String(f[key]) === String(v) }, t))));
  const ports = (info.ports || []).map(p => [p, p]);
  if (!f.port && ports.length) f.port = ports[0][0];
  const j = state.job, busy = running(j);
  return h("div", { class: "card" }, h("h2", {}, "Scan"),
    h("div", { class: "form" },
      sel("mode", "Connection", [["rtu", "RTU (serial)"], ["tcp", "TCP"]]),
      f.mode === "rtu" ? [ports.length ? sel("port", "Port", ports) : inp("port", "Port"),
        sel("baud", "Baud rate", [1200, 2400, 4800, 9600, 19200, 38400, 57600, 115200].map(b => [b, b]))]
        : [inp("ip", "IP address"), inp("tcp_port", "TCP port", "number")],
      sel("map", "Modbus map", [["auto", "Auto (match any)"], ...(info.maps || []).map(m => [m, m])]),
      inp("lo", "Address from", "number"), inp("hi", "Address to", "number"), inp("timeout_ms", "Timeout ms", "number")),
    h("div", { class: "actions" },
      h("button", { class: "primary", disabled: busy || !n.online, title: n.online ? "" : "The node is offline", onclick: startScan }, "Scan"),
      busy && h("button", { class: "danger", onclick: stopScan }, "Stop"),
      j && j.count > 0 && !busy && h("a", { href: `/api/jobs/${j.id}/export.zip` }, h("button", {}, "Download results (.zip)")),
      !n.online && h("span", { class: "muted" }, "Offline: seen " + ago(n.last_seen))),
    state.error && h("div", { class: "err" }, state.error));
}

function progressView() {
  const j = state.job;
  if (!j) return null;
  const p = j.progress || {}, total = Math.max(1, p.total || 1), done = Math.min(total, (p.cur || 0) - (p.lo || 0) + (j.state === "running" || j.state === "queued" ? 0 : 1));
  const pct = j.state === "done" ? 100 : Math.round(100 * Math.max(0, done) / total);
  const bar = h("div", { class: "bar" }, h("div", {}));
  bar.firstChild.style.width = pct + "%";
  const label = j.state === "queued" ? "Waiting for the node to pick it up…" : j.state === "running" ? `Scanning address ${p.cur ?? ""}…`
    : j.state === "done" ? `Scan complete: ${j.count} device(s)` : j.state === "cancelled" ? `Stopped: ${j.count} device(s) found` : j.state === "expired" ? "Expired: the node did not pick it up in time" : "Failed: " + (j.error || p.msg || "unknown error");
  return h("div", { class: "card" }, h("h2", {}, "Job " + j.id), bar, h("div", { class: j.state === "failed" || j.state === "expired" ? "bad" : "muted" }, label));
}

function devicesView() {
  const j = state.job;
  if (!j || !(j.devices || []).length) return null;
  const devs = [...j.devices].sort((a, b) => b.addr - a.addr);
  const cur = devs.find(d => d.addr === state.dev) || devs[0];
  const rows = devs.map(d => h("tr", { class: "pick" + (d === cur ? " active" : ""), onclick: () => { state.dev = d.addr; render(); } },
    h("td", { class: "num" }, d.addr), h("td", { class: d.kind === "ok" ? "ok" : "warn" }, (d.kind === "ok" ? "✓ " : "! ") + d.kind.toUpperCase()),
    h("td", {}, d.serial || "—"), h("td", {}, `${d.brand || ""} ${d.model || ""}`.trim() || "(unidentified)"), h("td", { class: "muted" }, d.map || "—")));
  const rd = (cur.readings || []).map(r => {
    const [v, u] = fmtValue(r), rw = r.row && r.row.access === "RW";
    return h("tr", {}, h("td", {}, r.name), h("td", { class: "num " + (r.err ? "bad" : "ok") }, v), h("td", { class: "muted" }, u),
      h("td", { class: rw ? "warn" : "muted" }, rw ? "RW" : "R"), h("td", { class: "muted" }, r.err || r.desc || ""));
  });
  return h("div", { class: "cols" },
    h("div", { class: "card" }, h("h2", {}, `Devices (${devs.length})`), h("div", { class: "scroll" }, h("table", {},
      h("thead", {}, h("tr", {}, ["Addr", "Status", "Serial", "Brand / Model", "Map"].map(t => h("th", {}, t)))), h("tbody", {}, rows)))),
    h("div", { class: "card" }, h("h2", {}, "Readings · device " + cur.addr),
      cur.map ? null : h("div", { class: "warn" }, "No map matched this device." + (cur.probe ? " Probe: " + cur.probe : "")),
      rd.length ? h("div", { class: "scroll" }, h("table", {}, h("thead", {}, h("tr", {}, ["Reading", "Value", "Unit", "Acc", "Note"].map(t => h("th", {}, t)))), h("tbody", {}, rd))) : null));
}

function historyView() {
  if (!state.history.length) return null;
  return h("div", { class: "card" }, h("h2", {}, "Recent scans"), h("div", { class: "hist" }, state.history.map(j =>
    h("div", { class: state.job && state.job.id === j.id ? "active" : "", onclick: () => openJob(j.id) },
      h("span", {}, `#${j.id} · ${j.params.mode === "tcp" ? j.params.ip : j.params.port} · ${j.params.lo}-${j.params.hi}`),
      h("span", { class: "muted" }, `${j.state} · ${j.count} device(s) · ${ago(j.created)}`)))));
}

function mainPanel() {
  const n = node();
  if (!n) return h("div", { class: "card muted" }, state.nodes.length ? "Select a node." : "Add a node to begin.");
  const info = n.info || {};
  return h("section", {},
    h("div", { class: "card" }, h("div", { style: undefined, class: "actions" },
      h("strong", {}, n.name), h("span", { class: n.online ? "ok" : "muted" }, n.online ? "● online" : "○ offline · seen " + ago(n.last_seen)),
      info.hostname && h("span", { class: "muted" }, `${info.hostname} · agent ${info.version || "?"}`),
      h("button", { class: "danger", onclick: removeNode }, "Remove"))),
    scanForm(), progressView(), devicesView(), historyView());
}

function render() {
  const focus = document.activeElement && document.activeElement.tagName === "INPUT" ? [document.activeElement.type, document.activeElement.value] : null;
  $app.replaceChildren();
  if (!state.authed) { $app.append(loginView()); return; }
  $app.append(h("header", {}, h("h1", {}, "ECOSUITE · COMMAND CENTER"), h("button", { onclick: logout }, "Sign out")),
    h("main", {}, sidebar(), mainPanel()));
  if (focus) { /* typing re-renders only on server events, never on keystrokes, so the form keeps its focus */ }
}

// ---------------------------------------------------------------- actions
async function refreshNodes() {
  state.nodes = await api("GET", "/api/nodes");
  state.authed = true;
  if (state.nodeId === null && state.nodes.length) await selectNode(state.nodes[0].id, false);
}

async function selectNode(id, draw = true) {
  state.nodeId = id; state.job = null; state.dev = null; state.error = "";
  const hist = await api("GET", `/api/nodes/${id}/jobs`);
  state.history = hist;
  if (hist.length) state.job = await api("GET", `/api/jobs/${hist[0].id}`);
  if (draw) render();
}

async function openJob(id) { state.job = await api("GET", `/api/jobs/${id}`); state.dev = null; render(); }

async function startScan() {
  const f = state.form, p = { mode: f.mode, lo: +f.lo, hi: +f.hi, timeout_ms: +f.timeout_ms, map: f.map };
  if (f.mode === "rtu") Object.assign(p, { port: f.port, baud: +f.baud }); else Object.assign(p, { ip: f.ip, tcp_port: +f.tcp_port });
  try {
    state.error = "";
    const { id } = await api("POST", `/api/nodes/${state.nodeId}/jobs`, { type: "scan", params: p });
    state.dev = null; state.job = await api("GET", `/api/jobs/${id}`); state.history = await api("GET", `/api/nodes/${state.nodeId}/jobs`);
  } catch (e) { state.error = e.message; }
  render();
}

async function stopScan() { if (state.job) { await api("POST", `/api/jobs/${state.job.id}/cancel`, {}); } }

async function addNode() {
  const name = prompt("Node name (letters, digits, space, . _ -)");
  if (!name) return;
  try { state.newNode = await api("POST", "/api/nodes", { name: name.trim() }); await refreshNodes(); state.nodeId = state.newNode.id; state.job = null; state.history = []; }
  catch (e) { alert(e.message); }
  render();
}

async function removeNode() {
  const n = node();
  if (!n || !confirm(`Remove node "${n.name}" and its scan history? Its agent will stop being accepted.`)) return;
  await api("DELETE", `/api/nodes/${n.id}`);
  state.nodeId = null; state.job = null; state.history = [];
  await refreshNodes(); render();
}

async function logout() { await api("POST", "/api/logout", {}); state.authed = false; state.nodeId = null; render(); }

// ---------------------------------------------------------------- live updates (server -> page by polling)
let ticking = false;
async function tick() {
  if (ticking || !state.authed) return;
  ticking = true;
  try {
    const before = JSON.stringify([state.nodes.map(n => [n.id, n.online]), state.job && [state.job.state, state.job.count, (state.job.progress || {}).cur]]);
    state.nodes = await api("GET", "/api/nodes");
    if (state.job && (running(state.job) || state.job.cancel)) {
      state.job = await api("GET", `/api/jobs/${state.job.id}`);
      if (!running(state.job)) state.history = await api("GET", `/api/nodes/${state.nodeId}/jobs`);
    }
    const after = JSON.stringify([state.nodes.map(n => [n.id, n.online]), state.job && [state.job.state, state.job.count, (state.job.progress || {}).cur]]);
    // device readings change without the counters moving, so a running job always redraws; otherwise only on change
    if (before !== after || (state.job && running(state.job))) {
      const active = document.activeElement;
      if (!(active && (active.tagName === "INPUT" || active.tagName === "SELECT"))) render();
    }
  } catch (e) { /* offline or logged out: the next tick tries again */ }
  ticking = false;
}

(async () => {
  try { await refreshNodes(); } catch (e) { state.authed = false; }
  render();
  setInterval(tick, 1500);
})();
