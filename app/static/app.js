"use strict";
/* AWS Cleanup UI. Plain JS, no build step, no external requests. */

const $ = (s, el = document) => el.querySelector(s);
const $$ = (s, el = document) => [...el.querySelectorAll(s)];
const esc = (v) => String(v ?? "").replace(/[&<>"']/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]));
const money = (n) => "$" + (Number(n) || 0).toLocaleString(undefined, { minimumFractionDigits: 2, maximumFractionDigits: 2 });
const SEV = ["CRITICAL", "HIGH", "MEDIUM", "LOW", "INFORMATIONAL"];
const SEV_COLOR = { CRITICAL: "#b91c1c", HIGH: "#ea580c", MEDIUM: "#eab308", LOW: "#3b82f6", INFORMATIONAL: "#94a3b8" };
const sevRank = (s) => { const i = SEV.indexOf(s); return i < 0 ? 9 : i; };
const PAGE = 100;

const S = {
  reports: [], reportId: null, items: [], byId: new Map(), identity: null,
  view: "overview", selected: new Set(), filters: {}, sort: {}, page: {}, lastClicked: null,
};

/* ---------- api ---------- */
async function api(path, opts = {}) {
  const init = { method: opts.method || "GET", headers: { "X-AWS-Cleanup": "1" } };
  if (opts.body instanceof FormData) init.body = opts.body;
  else if (opts.body !== undefined) { init.body = JSON.stringify(opts.body); init.headers["Content-Type"] = "application/json"; }
  const r = await fetch(path, init);
  let data = null;
  try { data = await r.json(); } catch { /* empty */ }
  if (!r.ok) throw new Error((data && (typeof data.detail === "string" ? data.detail : JSON.stringify(data.detail))) || r.statusText);
  return data;
}

function toast(msg, kind = "") {
  const t = document.createElement("div");
  t.className = "toast " + kind;
  t.textContent = msg;
  $("#toasts").appendChild(t);
  setTimeout(() => t.remove(), kind === "err" ? 8000 : 4000);
}

/* ---------- data ---------- */
async function loadIdentity() {
  $("#identity").className = "identity";
  $("#identity").innerHTML = `<i class="dot"></i><span>Checking AWS sign-in…</span>`;
  try { S.identity = await api("/api/identity"); } catch (e) { S.identity = { ok: false, error: e.message, profiles: [] }; }
  renderIdentity();
  startCreatorScan();
}

function reportAccounts() {
  const r = S.reports.find((x) => x.id === S.reportId);
  return r ? Object.keys(r.accounts || {}) : [];
}

function renderIdentity() {
  const id = S.identity || {};
  const el = $("#identity");
  const accts = reportAccounts();
  if (!id.ok) {
    el.className = "identity bad";
    el.innerHTML = `<i class="dot"></i><span title="${esc(id.error)}">Not signed in to AWS${id.profile ? " (" + esc(id.profile) + ")" : ""}</span>`;
  } else if (accts.length && !accts.includes(id.account)) {
    el.className = "identity warn";
    el.innerHTML = `<i class="dot"></i><span title="${esc(id.arn)}">Signed in to ${esc(id.account)}, report is for ${esc(accts.join(", "))}</span>`;
  } else {
    el.className = "identity ok";
    const parts = (id.arn || "").split("/");
    let role = parts.length > 2 ? parts[1] : parts.slice(-1)[0] || id.arn;
    role = role.replace(/^AWSReservedSSO_/, "").replace(/_[0-9a-f]{8,}$/, "");
    el.innerHTML = `<i class="dot"></i><span title="${esc(id.arn)}">${esc(id.account)} · ${esc(role)}</span>`;
  }
  const sel = $("#profile");
  const profiles = id.profiles || [];
  sel.innerHTML = `<option value="">Default credentials</option>` + profiles.map((p) => `<option ${p === id.profile ? "selected" : ""}>${esc(p)}</option>`).join("");
}

async function loadReports(selectId) {
  S.reports = await api("/api/reports");
  if (selectId) S.reportId = selectId;
  if (!S.reports.find((r) => r.id === S.reportId)) S.reportId = S.reports[0]?.id ?? null;
  renderReportCard();
  await loadItems();
}

async function loadItems() {
  S.selected.clear();
  if (S.reportId == null) { S.items = []; S.byId = new Map(); }
  else {
    S.items = await api(`/api/reports/${S.reportId}/items`);
    S.byId = new Map(S.items.map((i) => [i.id, i]));
  }
  renderBadges();
  renderIdentity();
  render();
  startCreatorScan();
}

let scanTimer = null;
async function startCreatorScan(force = false) {
  const id = S.identity;
  if (S.reportId == null || !id?.ok || !reportAccounts().includes(id.account)) return;
  if (!force && !S.items.some((i) => !i.created_by)) return;
  try {
    const st = await api(`/api/reports/${S.reportId}/creators${force ? "?force=true" : ""}`, { method: "POST" });
    showScan(st);
    if (st.running) pollScan(0);
  } catch (e) { toast(e.message, "err"); }
}

async function pollScan(n) {
  clearTimeout(scanTimer);
  const st = await api("/api/creators/status");
  showScan(st);
  if (st.running) {
    if (n % 5 === 4) refreshItems();
    scanTimer = setTimeout(() => pollScan(n + 1), 2000);
  } else {
    await refreshItems();
    if (st.errors) toast(`Could not look up ${st.errors} creator(s): ${st.error}`, "err");
  }
}

function showScan(st) {
  const el = $("#scan");
  if (st.running) {
    el.classList.remove("hidden");
    const pct = st.total ? Math.round((st.done / st.total) * 100) : 0;
    el.innerHTML = `<i class="spin"></i><span class="txt">Looking up who created each resource in CloudTrail</span><div class="meter"><div style="width:${pct}%"></div></div><span class="n">${st.done} of ${st.total}</span><span class="faint">The Created by column fills in as results arrive.</span>`;
  }
  else el.classList.add("hidden");
}

async function refreshItems() {
  if (S.reportId == null) return;
  const keep = new Set(S.selected);
  S.items = await api(`/api/reports/${S.reportId}/items`);
  S.byId = new Map(S.items.map((i) => [i.id, i]));
  S.selected = new Set([...keep].filter((id) => S.byId.has(id)));
  renderBadges();
  render();
}

function renderReportCard() {
  const r = S.reports.find((x) => x.id === S.reportId);
  $("#report-card").innerHTML = r
    ? `<div class="faint">Current report</div><b>${esc(r.title.replace("Weekly AWS report: ", ""))}</b><div>Generated ${esc(r.generated)} UTC</div><div class="faint">${esc(Object.values(r.accounts).join(", "))}</div>`
    : `<div class="faint">No report imported yet</div>`;
}

const cost = () => S.items.filter((i) => i.source === "cost");
const sh = () => S.items.filter((i) => i.source === "securityhub");
const gd = () => S.items.filter((i) => i.source === "guardduty");
const sgItems = () => S.items.filter((i) => i.fix === "revoke-open-ingress");
const CLUSTER_FIXES = ["delete-eks-cluster", "delete-ecs-cluster"];
const isDone = (i) => i.app_state === "deleted" || i.app_state === "fixed";

function sgGroups() { return groupBy(sgItems()); }
function clusterGroups() { return groupBy(S.items.filter((i) => CLUSTER_FIXES.includes(i.fix))); }

function groupBy(list) {
  const m = new Map();
  for (const i of list) {
    const k = i.region + "|" + i.resource_arn;
    if (!m.has(k)) m.set(k, { key: k, ids: [], items: [], controls: [], severity: "LOW", region: i.region, owner: i.owner, resource_id: i.resource_id, resource_arn: i.resource_arn, account_id: i.account_id, account_name: i.account_name, fix: i.fix });
    const g = m.get(k);
    g.ids.push(i.id); g.items.push(i); g.controls.push(i.action);
    if (sevRank(i.severity) < sevRank(g.severity)) g.severity = i.severity;
    g.live = g.live || i.live; g.created_by = g.created_by || i.created_by; g.console_url = i.console_url; g.app_state = i.app_state; g.app_note = i.app_note; g.new_this_week = g.new_this_week || i.new_this_week;
  }
  return [...m.values()];
}

function renderBadges() {
  const openCost = cost().filter((i) => i.actionable && !isDone(i)).length;
  const openSg = sgGroups().filter((g) => !isDone(g)).length;
  $("#b-cost").textContent = S.items.length ? openCost || "" : "";
  $("#b-sg").textContent = S.items.length ? openSg || "" : "";
  const openCl = clusterGroups().filter((g) => !isDone(g)).length;
  $("#b-cl").textContent = S.items.length ? openCl || "" : "";
  $("#b-sh").textContent = sh().length || "";
  $("#b-gd").textContent = gd().length || "";
}

/* ---------- routing ---------- */
const TITLES = {
  overview: ["Overview", ""],
  cost: ["Cost savings", "Cost Optimization Hub recommendations. Unused EBS volumes can be snapshotted and deleted here."],
  clusters: ["Clusters", "EKS and ECS clusters in the report. Deleting removes node groups, Fargate profiles and services first, then the cluster."],
  sg: ["Open security groups", "Security groups Security Hub flags as open to the internet. The fix removes 0.0.0.0/0 and ::/0 inbound rules."],
  securityhub: ["Security Hub", "All failed controls in the report, for review."],
  guardduty: ["GuardDuty", "Threat findings in the report, for review."],
  history: ["Cleanup history", "Everything deleted or fixed from this app. Verify in AWS to confirm each one is still gone."],
  activity: ["Activity log", "Every dry run and change made from this app, step by step."],
  reports: ["Imported reports", "Each weekly import is kept so you can compare and go back."],
};

function go(view) {
  S.view = view;
  location.hash = view;
  $$("#nav a").forEach((a) => a.classList.toggle("active", a.dataset.view === view));
  closeDrawer();
  render();
}

function render() {
  const [t, sub] = TITLES[S.view] || TITLES.overview;
  $("#title").textContent = t;
  $("#subtitle").textContent = sub;
  const v = $("#view");
  if (!S.reports.length && !["activity", "history"].includes(S.view)) { renderImport(v); updateSelbar(); return; }
  ({ overview: renderOverview, cost: renderCost, sg: renderSg, clusters: renderClusters, securityhub: renderSh, guardduty: renderGd, history: renderHistory, activity: renderActivity, reports: renderReports }[S.view] || renderOverview)(v);
  updateSelbar();
}

/* ---------- import ---------- */
function renderImport(v) {
  v.innerHTML = `
  <div class="hero">
    <div class="drop" id="drop">
      <div class="big">Import this week's CloudOps report</div>
      <div class="muted">Drop the .xlsx here or click to choose it</div>
    </div>
    <div class="steps">
      <div><b>1. Review</b>Savings, security findings and owners in one place, filterable.</div>
      <div><b>2. Check live</b>The app confirms each resource still exists and is safe to change.</div>
      <div><b>3. Clean up</b>Dry run first. Volumes are snapshotted before deletion. Everything is logged.</div>
    </div>
  </div>`;
  $("#drop").onclick = () => $("#file").click();
}

async function importFile(file) {
  if (!file) return;
  if (!/\.xlsx$/i.test(file.name)) { toast("Choose the .xlsx report file", "err"); return; }
  const fd = new FormData();
  fd.append("file", file);
  toast(`Importing ${file.name}…`);
  try {
    const r = await api("/api/reports", { method: "POST", body: fd });
    toast(`Imported ${r.counts.cost} cost items, ${r.counts.securityhub} Security Hub and ${r.counts.guardduty} GuardDuty findings`, "ok");
    await loadReports(r.id);
    go("overview");
  } catch (e) { toast(e.message, "err"); }
}

/* ---------- overview ---------- */
function renderOverview(v) {
  const c = cost();
  const del = c.filter((i) => i.fix === "delete-volume" && !i.beyond_report);
  const delOpen = del.filter((i) => !isDone(i) && i.app_state !== "kept");
  const allSavings = c.reduce((a, i) => a + i.savings, 0);
  const delSavings = delOpen.reduce((a, i) => a + i.savings, 0);
  const sgs = sgGroups();
  const sgOpen = sgs.filter((g) => !isDone(g) && g.app_state !== "kept");
  const shs = sh();
  const sevCount = Object.fromEntries(SEV.map((s) => [s, shs.filter((i) => i.severity === s).length]));
  const done = S.items.filter(isDone);
  const savedDone = done.filter((i) => i.source === "cost").reduce((a, i) => a + i.savings, 0);

  const byAction = {};
  for (const i of c) { const k = `${i.action} ${i.resource_type}`; byAction[k] = byAction[k] || { n: 0, s: 0 }; byAction[k].n++; byAction[k].s += i.savings; }
  const actRows = Object.entries(byAction).sort((a, b) => b[1].s - a[1].s);
  const maxS = Math.max(1, ...actRows.map(([, x]) => x.s));

  const controls = {};
  for (const i of shs) { controls[i.action] = controls[i.action] || { n: 0, title: i.title, sev: i.severity }; controls[i.action].n++; }
  const topControls = Object.entries(controls).sort((a, b) => sevRank(a[1].sev) - sevRank(b[1].sev) || b[1].n - a[1].n).slice(0, 8);
  const totalSh = shs.length || 1;

  v.innerHTML = `
  <div class="grid kpis">
    <div class="card pad kpi"><div class="label">Savings you can act on now</div><div class="value">${money(delSavings)}<span class="faint" style="font-size:15px">/mo</span></div><div class="sub">${delOpen.length} unused volumes to delete${savedDone ? ` · ${money(savedDone)}/mo already saved` : ""}</div></div>
    <div class="card pad kpi"><div class="label">All cost recommendations</div><div class="value">${money(allSavings)}<span class="faint" style="font-size:15px">/mo</span></div><div class="sub">${c.length} recommendations (estimates can overlap)</div></div>
    <div class="card pad kpi"><div class="label">Open security groups</div><div class="value">${sgOpen.length}</div><div class="sub">${sgs.filter((g) => g.severity === "CRITICAL").length} critical · fixable here</div></div>
    <div class="card pad kpi"><div class="label">Security findings</div><div class="value">${shs.length + gd().length}</div><div class="sub">${sevCount.CRITICAL} critical · ${sevCount.HIGH} high · ${gd().length} GuardDuty</div></div>
  </div>
  <div class="grid two">
    <div class="card pad">
      <h3>Start here</h3>
      <div class="cta" data-go="cost" data-preset="delete"><div><div class="t">Delete ${delOpen.length} unused EBS volumes</div><div class="d">Snapshot first, then delete. Saves about ${money(delSavings)} a month.</div></div><span class="pill blue">Review →</span></div>
      <div class="cta" data-go="sg"><div><div class="t">Close ${sgOpen.length} security groups open to the internet</div><div class="d">Removes 0.0.0.0/0 and ::/0 inbound rules. Removed rules are saved so they can be restored.</div></div><span class="pill blue">Review →</span></div>
      ${clusterGroups().length ? `<div class="cta" data-go="clusters"><div><div class="t">Review ${clusterGroups().filter((g) => !isDone(g)).length} EKS and ECS clusters</div><div class="d">Delete unused clusters: node groups and services go first, then the cluster.</div></div><span class="pill blue">Review →</span></div>` : ""}
      <div class="cta" data-go="securityhub"><div><div class="t">Review ${shs.length} Security Hub findings</div><div class="d">${sevCount.CRITICAL} critical and ${sevCount.HIGH} high across ${Object.keys(controls).length} controls.</div></div><span class="pill">Open →</span></div>
      <h3 style="margin-top:22px">Savings by recommendation</h3>
      <div class="bars">${actRows.map(([k, x]) => `<div class="row"><div>${esc(k)} <span class="faint">(${x.n})</span></div><div class="track"><div class="fill" style="width:${(x.s / maxS) * 100}%"></div></div><div class="num">${money(x.s)}</div></div>`).join("")}</div>
    </div>
    <div class="card pad">
      <h3>Security Hub by severity</h3>
      <div class="sevbar">${SEV.map((s) => sevCount[s] ? `<div title="${s}: ${sevCount[s]}" style="width:${(sevCount[s] / totalSh) * 100}%;background:${SEV_COLOR[s]}"></div>` : "").join("")}</div>
      <div class="legend">${SEV.filter((s) => sevCount[s]).map((s) => `<span><i style="background:${SEV_COLOR[s]}"></i>${s[0] + s.slice(1).toLowerCase()} ${sevCount[s]}</span>`).join("")}</div>
      <h3 style="margin-top:20px">Top failing controls</h3>
      <table class="small-table"><tbody>${topControls.map(([k, x]) => `<tr data-control="${esc(k)}"><td><span class="sev ${x.sev}">${x.sev}</span></td><td class="mono">${esc(k)}</td><td>${esc(x.title)}</td><td class="num">${x.n}</td></tr>`).join("")}</tbody></table>
    </div>
  </div>`;
  $$(".cta", v).forEach((el) => (el.onclick = () => {
    if (el.dataset.preset === "delete") S.filters.cost = { ...(S.filters.cost || {}), scope: "actionable" };
    go(el.dataset.go);
  }));
  $$("tr[data-control]", v).forEach((tr) => (tr.onclick = () => { S.filters.securityhub = { control: tr.dataset.control }; go("securityhub"); }));
}

/* ---------- generic table ---------- */
function liveCell(l, appState) {
  if (appState === "deleted") return `<span class="pill green">Deleted</span>`;
  if (appState === "fixed") return `<span class="pill green">Fixed</span>`;
  if (appState === "kept") return `<span class="pill purple" title="Marked keep">Kept</span>`;
  if (!l) return `<span class="pill">Not checked</span>`;
  const map = {
    ready: ["green", "Ready"], attached: ["amber", "Attached"], gone: ["", "Already gone"], protected: ["purple", "Protected tag"],
    busy: ["amber", "Busy"], managed: ["amber", "Auto Scaling"], error: ["red", "Check failed"], clean: ["", "Already fixed"], "wrong-account": ["red", "Wrong account"],
  };
  const [c, t] = map[l.live] || ["", l.live];
  return `<span class="pill ${c}" title="${esc(l.detail)}">${t}</span>`;
}

function creatorText(c) {
  if (!c) return "";
  return ["found", "used-by", "earliest"].includes(c.status) ? c.user || "" : "";
}

function creatorCell(c) {
  if (!c) return `<span class="faint" title="Not looked up yet">…</span>`;
  const when = c.time ? c.time.slice(0, 10) : "";
  if (c.status === "found") return `<div>${esc(c.user || "unknown")}</div><div class="res-sub" title="${esc(c.event)} at ${esc(c.time)} UTC">${esc(c.event)} · ${esc(when)}</div>`;
  if (c.status === "used-by") return `<div>${esc(c.user || "unknown")}</div><div class="res-sub">Key used by · ${esc(when)}</div>`;
  if (c.status === "earliest") return `<div>${esc(c.user || "unknown")}<span class="faint" title="${esc(c.note)}"> *</span></div><div class="res-sub" title="${esc(c.note)}">Earliest seen: ${esc(c.event)}</div>`;
  if (c.status === "unknown") return `<span class="faint" title="${esc(c.note)}">Unknown (over 90 days)</span>`;
  if (c.status === "n/a") return `<span class="faint">n/a</span>`;
  return `<span class="pill red" title="${esc(c.note)}">Lookup failed</span>`;
}

function consoleLink(url) {
  return url ? ` <a class="ext" href="${esc(url)}" target="_blank" rel="noopener" title="Open in AWS console" onclick="event.stopPropagation()">↗</a>` : "";
}

const ownerCell = (r) => r.owner === "owner_not_set" || !r.owner ? `<span class="faint">Not set</span>` : `<span title="${esc(r.owner)}">${esc(r.owner)}</span>`;
const creatorCol = { label: "Created by", cls: "creator", sort: (r) => creatorText(r.created_by) || "~", render: (r) => creatorCell(r.created_by) };
const creatorFilter = (all, f) => `<select data-f="creator">${opts(uniq(all.map((i) => creatorText(i.created_by))), f.creator, "Anyone")}</select>`;
const creatorMatch = (i, f) => !f.creator || creatorText(i.created_by) === f.creator;

function uniq(arr) { return [...new Set(arr.filter(Boolean))].sort(); }
function opts(values, cur, all) { return `<option value="">${all}</option>` + values.map((v) => `<option ${v === cur ? "selected" : ""} value="${esc(v)}">${esc(v)}</option>`).join(""); }

/* Column preferences (widths and hidden columns) are kept in the browser. */
const PREF_KEY = "aws-cleanup-columns";
const prefs = (() => { try { return JSON.parse(localStorage.getItem(PREF_KEY)) || {}; } catch { return {}; } })();
function colPref(key) { return (prefs[key] = prefs[key] || { w: {}, hide: [] }); }
function savePrefs() { try { localStorage.setItem(PREF_KEY, JSON.stringify(prefs)); } catch { /* private mode */ } }
const widthStyle = (w) => (w ? ` style="width:${w}px;min-width:${w}px;max-width:${w}px"` : "");

function table(v, { key, rows, cols: allCols, selectable, toolbar, onRow, emptyText }) {
  const pref = colPref(key);
  const cols = allCols.filter((c) => !pref.hide.includes(c.label));
  const sort = S.sort[key] || (S.sort[key] = defaultSort(key, allCols));
  const sortCol = allCols.find((c) => c.label === sort.label && c.sort);
  if (sortCol) rows = [...rows].sort((a, b) => { const x = sortCol.sort(a), y = sortCol.sort(b); return (x < y ? -1 : x > y ? 1 : 0) * (sort.dir || 1); });
  const pages = Math.max(1, Math.ceil(rows.length / PAGE));
  const page = Math.min(S.page[key] || 0, pages - 1);
  const shown = rows.slice(page * PAGE, page * PAGE + PAGE);
  const selRows = selectable ? rows.filter(selectable) : [];
  const allSel = selRows.length && selRows.every((r) => r.ids.every((id) => S.selected.has(id)));
  const cell = (c, i) => `class="${c.cls || ""} ${pref.w[c.label] ? "fixw" : ""}" data-c="${i}"${widthStyle(pref.w[c.label])}`;

  v.innerHTML = `
    <div class="toolbar">${toolbar}<span class="spacer"></span><span class="count">${rows.length.toLocaleString()} rows</span>
      <div class="colmenu-wrap"><button class="btn" id="colbtn" title="Show, hide or reset columns">Columns</button>
        <div class="colmenu hidden" id="colmenu">
          <div class="colmenu-title">Show columns</div>
          ${allCols.map((c) => `<label><input type="checkbox" data-col="${esc(c.label)}" ${pref.hide.includes(c.label) ? "" : "checked"}> ${esc(c.label)}</label>`).join("")}
          <div class="colmenu-foot"><button class="btn sm ghost" id="colreset">Reset widths and columns</button></div>
          <div class="faint" style="font-size:12px;padding:4px 2px 0">Drag a column's right edge to resize it.</div>
        </div></div>
    </div>
    <div class="tablewrap"><table>
      <thead><tr>${selectable ? `<th class="cb"><input type="checkbox" id="selall" ${allSel ? "checked" : ""} ${selRows.length ? "" : "disabled"} title="Select all ${selRows.length} actionable rows matching the filters"></th>` : ""}
      ${cols.map((c, i) => `<th ${cell(c, i).replace('class="', `class="${c.sort ? "sortable " : ""}`)} data-l="${esc(c.label)}"><span class="thl">${c.label}${sort.label === c.label ? `<span class="arrow">${sort.dir > 0 ? "▲" : "▼"}</span>` : ""}</span><span class="rs" title="Drag to resize"></span></th>`).join("")}</tr></thead>
      <tbody>${shown.map((r, idx) => {
        const can = selectable && selectable(r);
        const sel = r.ids && r.ids.length && r.ids.every((id) => S.selected.has(id));
        return `<tr data-idx="${idx}" class="${sel ? "sel" : ""} ${r.dim ? "dim" : ""}">${selectable ? `<td class="cb"><input type="checkbox" ${sel ? "checked" : ""} ${can ? "" : `disabled title="${esc(r.why || "Review only")}"`}></td>` : ""}${cols.map((c, i) => `<td ${cell(c, i)}>${c.render(r)}</td>`).join("")}</tr>`;
      }).join("") || `<tr><td colspan="${cols.length + 1}" class="empty">${emptyText || "Nothing matches these filters."}</td></tr>`}</tbody>
    </table>
    ${pages > 1 ? `<div class="pager">Page ${page + 1} of ${pages}<button class="btn sm" id="pprev" ${page ? "" : "disabled"}>Previous</button><button class="btn sm" id="pnext" ${page < pages - 1 ? "" : "disabled"}>Next</button></div>` : ""}
    </div>`;

  $$("th.sortable", v).forEach((th) => (th.onclick = (e) => {
    if (e.target.classList.contains("rs") || S._resized) { S._resized = false; return; }
    const label = th.dataset.l;
    const c = allCols.find((x) => x.label === label);
    S.sort[key] = { label, dir: sort.label === label ? -(sort.dir || 1) : (c.desc ? -1 : 1) };
    render();
  }));
  // column resize
  $$("th .rs", v).forEach((h) => (h.onmousedown = (e) => {
    e.preventDefault(); e.stopPropagation();
    const th = h.parentElement, ci = th.dataset.c, label = th.dataset.l;
    const x0 = e.clientX, w0 = th.getBoundingClientRect().width;
    const cells = $$(`[data-c="${ci}"]`, v);
    document.body.classList.add("resizing");
    const move = (ev) => {
      const w = Math.max(60, Math.round(w0 + ev.clientX - x0));
      cells.forEach((el) => { el.style.width = el.style.minWidth = el.style.maxWidth = w + "px"; el.classList.add("fixw"); });
      pref.w[label] = w;
    };
    const up = () => {
      document.removeEventListener("mousemove", move); document.removeEventListener("mouseup", up);
      document.body.classList.remove("resizing");
      S._resized = true; setTimeout(() => (S._resized = false), 50);
      savePrefs();
    };
    document.addEventListener("mousemove", move); document.addEventListener("mouseup", up);
  }));
  $$("th .rs", v).forEach((h) => (h.ondblclick = (e) => { e.stopPropagation(); delete pref.w[h.parentElement.dataset.l]; savePrefs(); render(); }));
  // column menu
  $("#colbtn", v).onclick = (e) => { e.stopPropagation(); $("#colmenu", v).classList.toggle("hidden"); };
  $("#colmenu", v).onclick = (e) => e.stopPropagation();
  $$("[data-col]", v).forEach((cb) => (cb.onchange = () => {
    const l = cb.dataset.col;
    pref.hide = cb.checked ? pref.hide.filter((x) => x !== l) : [...pref.hide, l];
    if (allCols.length - pref.hide.length < 1) pref.hide = pref.hide.filter((x) => x !== l);
    savePrefs(); render(); $("#colmenu").classList.remove("hidden");
  }));
  $("#colreset", v).onclick = () => { prefs[key] = { w: {}, hide: [] }; savePrefs(); render(); };

  if ($("#pprev", v)) { $("#pprev", v).onclick = () => { S.page[key] = page - 1; render(); }; $("#pnext", v).onclick = () => { S.page[key] = page + 1; render(); }; }
  const selall = $("#selall", v);
  if (selall) selall.onchange = () => { for (const r of selRows) for (const id of r.ids) selall.checked ? S.selected.add(id) : S.selected.delete(id); render(); };
  $$("tbody tr[data-idx]", v).forEach((tr) => {
    const r = shown[+tr.dataset.idx];
    tr.onclick = (e) => {
      if (e.target.closest("a")) return;
      const cb = e.target.closest("td.cb");
      if (cb) {
        if (!selectable || !selectable(r)) return;
        const idx = page * PAGE + (+tr.dataset.idx);
        const on = !r.ids.every((id) => S.selected.has(id));
        let targets = [r];
        if (e.shiftKey && S.lastClicked?.key === key) {
          const [a, b] = [S.lastClicked.idx, idx].sort((x, y) => x - y);
          targets = rows.slice(a, b + 1).filter(selectable);
        }
        for (const t of targets) for (const id of t.ids) on ? S.selected.add(id) : S.selected.delete(id);
        S.lastClicked = { key, idx };
        render();
        return;
      }
      onRow && onRow(r);
    };
  });
  // keep search focus while typing
  const q = $("input[type=search]", v);
  if (q && S._focusSearch) { q.focus(); q.setSelectionRange(q.value.length, q.value.length); S._focusSearch = false; }
}
document.addEventListener("click", () => $("#colmenu")?.classList.add("hidden"));

function defaultSort(key, cols) {
  const want = { cost: "Savings/mo", sg: "Severity", clusters: "Severity", securityhub: "Severity", guardduty: "Severity", activity: "Time (UTC)", history: "When (UTC)" }[key];
  const c = cols.find((x) => x.label === want);
  return c ? { label: c.label, dir: c.desc ? -1 : 1 } : {};
}

function bindFilters(v, key) {
  $$("[data-f]", v).forEach((el) => {
    const ev = el.tagName === "INPUT" ? "input" : "change";
    el.addEventListener(ev, () => {
      S.filters[key] = { ...(S.filters[key] || {}), [el.dataset.f]: el.value };
      S.page[key] = 0;
      if (el.tagName === "INPUT") S._focusSearch = true;
      render();
    });
  });
  $$("[data-seg]", v).forEach((b) => (b.onclick = () => { S.filters[key] = { ...(S.filters[key] || {}), [b.dataset.seg]: b.dataset.val }; S.page[key] = 0; render(); }));
}

const matchQ = (q, ...fields) => !q || fields.join(" ").toLowerCase().includes(q.toLowerCase());
function seg(name, cur, options) { return `<div class="segmented">${options.map(([v, l]) => `<button data-seg="${name}" data-val="${v}" class="${(cur || "") === v ? "on" : ""}">${l}</button>`).join("")}</div>`; }

/* ---------- cost ---------- */
function renderCost(v) {
  const f = S.filters.cost || (S.filters.cost = { scope: "open" });
  const all = cost();
  const rows = all.filter((i) =>
    (f.scope !== "open" || !isDone(i)) &&
    (f.scope !== "actionable" || (i.actionable && !i.beyond_report && !isDone(i))) &&
    (f.scope !== "beyond" || (i.beyond_report && !isDone(i))) &&
    (f.scope !== "done" || isDone(i)) &&
    (!f.region || i.region === f.region) && (!f.action || `${i.action} ${i.resource_type}` === f.action) &&
    (!f.owner || i.owner === f.owner) && creatorMatch(i, f) && (!f.live || (f.live === "none" ? !i.live && !i.app_state : (i.live?.live === f.live || i.app_state === f.live))) &&
    matchQ(f.q, i.resource_id, i.resource_arn, i.recommendation, i.owner, i.live?.name, creatorText(i.created_by))
  ).map((i) => ({ ...i, ids: [i.id], dim: isDone(i) || i.app_state === "kept", why: isDone(i) ? "Already done" : i.app_state === "kept" ? "Marked keep" : "Review only: this app does not change this resource type" }));

  table(v, {
    key: "cost", rows,
    selectable: (r) => r.actionable && !isDone(r) && r.app_state !== "kept",
    toolbar: `<input type="search" data-f="q" placeholder="Search volume, owner, name…  ( / )" value="${esc(f.q || "")}">
      ${seg("scope", f.scope, [["open", "Open"], ["actionable", "Delete recommended"], ["beyond", "Resize recommended"], ["done", "Done"], ["", "All"]])}
      <select data-f="action">${opts(uniq(all.map((i) => `${i.action} ${i.resource_type}`)), f.action, "All actions")}</select>
      <select data-f="region">${opts(uniq(all.map((i) => i.region)), f.region, "All regions")}</select>
      <select data-f="owner">${opts(uniq(all.map((i) => i.owner)), f.owner, "All owners")}</select>
      ${creatorFilter(all, f)}
      <select data-f="live">${opts(["ready", "attached", "gone", "protected", "kept", "deleted"], f.live, "Any live status").replace('Any live status</option>', 'Any live status</option><option value="none" ' + (f.live === "none" ? "selected" : "") + '>Not checked</option>')}</select>`,
    cols: [
      { label: "Resource", sort: (r) => r.resource_id, render: (r) => `<div class="res"><span class="mono">${esc(r.resource_id)}</span>${consoleLink(r.console_url)}${r.new_this_week ? `<span class="new">NEW</span>` : ""}</div><div class="res-sub">${[r.region, r.live?.name, r.live?.size_gb ? `${r.live.size_gb} GiB ${r.live.volume_type || ""}` : "", r.live?.instance_type ? `${r.live.instance_type} · ${r.live.state}` : "", r.live?.running != null ? `${r.live.running}/${r.live.desired} tasks` : ""].filter(Boolean).map(esc).join(" · ")}</div>` },
      { label: "Recommendation", cls: "rec", sort: (r) => r.action, render: (r) => `<div>${esc(r.action)} <span class="faint">${esc(r.resource_type)}</span></div><div class="res-sub">${r.beyond_report ? `${esc(r.extra?.current || "")} → ` : ""}${esc(r.recommendation)}</div>` },
      { label: "Owner", cls: "nw owner wide-only", sort: (r) => r.owner, render: ownerCell },
      creatorCol,
      { label: "First reported", cls: "nw wide-only", sort: (r) => r.first_seen, render: (r) => esc(r.first_seen) },
      { label: "Savings/mo", cls: "num", desc: true, sort: (r) => r.savings, render: (r) => `${money(r.savings)}${r.beyond_report && r.monthly_cost ? `<div class="res-sub" title="Current monthly cost: what deleting it would save">cost ${money(r.monthly_cost)}</div>` : ""}` },
      { label: "Live status", sort: (r) => r.app_state || r.live?.live || "", render: (r) => liveCell(r.live, r.app_state) },
    ],
    onRow: openDrawer,
  });
  bindFilters(v, "cost");
}

/* ---------- security groups ---------- */
function renderClusters(v) { renderGroupView(v, "clusters", clusterGroups(), "cluster"); }
function renderSg(v) { renderGroupView(v, "sg", sgGroups(), "sg"); }

function renderGroupView(v, key, all, kind) {
  const f = S.filters[key] || (S.filters[key] = { scope: "open" });
  const rows = all.filter((g) =>
    (f.scope !== "open" || (!isDone(g))) && (f.scope !== "done" || isDone(g)) &&
    (!f.region || g.region === f.region) && (!f.severity || g.severity === f.severity) && (!f.owner || g.owner === f.owner) && creatorMatch(g, f) &&
    (!f.kind || g.fix === f.kind) &&
    matchQ(f.q, g.resource_id, g.owner, g.controls.join(" "), g.live?.name, creatorText(g.created_by))
  ).map((g) => ({ ...g, dim: isDone(g) || g.app_state === "kept", why: isDone(g) ? "Already fixed" : "Marked keep" }));

  table(v, {
    key, rows,
    selectable: (r) => !isDone(r) && r.app_state !== "kept",
    emptyText: kind === "cluster" ? "No EKS or ECS clusters in this report." : undefined,
    toolbar: `<input type="search" data-f="q" placeholder="Search ${kind === "sg" ? "group" : "cluster"}, owner, creator…  ( / )" value="${esc(f.q || "")}">
      ${kind === "cluster" ? `<select data-f="kind">${opts([], "", "EKS and ECS")}<option value="delete-eks-cluster" ${f.kind === "delete-eks-cluster" ? "selected" : ""}>EKS</option><option value="delete-ecs-cluster" ${f.kind === "delete-ecs-cluster" ? "selected" : ""}>ECS</option></select>` : ""}
      ${seg("scope", f.scope, [["open", "To fix"], ["done", "Done"], ["", "All"]])}
      <select data-f="severity">${opts(SEV.filter((s) => all.some((g) => g.severity === s)), f.severity, "All severities")}</select>
      <select data-f="region">${opts(uniq(all.map((g) => g.region)), f.region, "All regions")}</select>
      <select data-f="owner">${opts(uniq(all.map((g) => g.owner)), f.owner, "All owners")}</select>
      ${creatorFilter(all, f)}`,
    cols: [
      { label: "Severity", sort: (r) => sevRank(r.severity), render: (r) => `<span class="sev ${r.severity}">${r.severity}</span>` },
      { label: kind === "sg" ? "Security group" : "Cluster", sort: (r) => r.resource_id, render: (r) => `<div class="res">${kind === "cluster" ? `<span class="chip">${r.fix === "delete-eks-cluster" ? "EKS" : "ECS"}</span>` : ""}<span class="mono">${esc(r.resource_id)}</span>${consoleLink(r.console_url)}${r.new_this_week ? `<span class="new">NEW</span>` : ""}</div><div class="res-sub" title="${esc(kind === "sg" ? (r.live?.open_rules || []).join("; ") : r.live?.detail || "")}">${[r.region, kind === "sg" ? r.live?.name : "", kind === "sg" ? (r.live?.open_rules || []).join("; ") : r.live?.live === "ready" ? r.live.detail : ""].filter(Boolean).map(esc).join(" · ")}</div>` },
      { label: "Failed controls", cls: "controls", sort: (r) => r.controls.length, render: (r) => r.controls.map((c) => `<span class="chip">${esc(c)}</span>`).join("") },
      
      { label: "Owner", cls: "nw owner", sort: (r) => r.owner, render: ownerCell },
      creatorCol,
      { label: "Live status", sort: (r) => r.app_state || r.live?.live || "", render: (r) => liveCell(r.live, r.app_state) },
    ],
    onRow: (g) => openDrawer(g.items[0], g),
  });
  bindFilters(v, key);
}

/* ---------- security hub (review) ---------- */
function renderSh(v) {
  const f = S.filters.securityhub || (S.filters.securityhub = {});
  const all = sh();
  const rows = all.filter((i) =>
    (!f.severity || i.severity === f.severity) && (!f.control || i.action === f.control) && (!f.rtype || i.resource_type === f.rtype) &&
    (!f.region || i.region === f.region) && (!f.owner || i.owner === f.owner) && creatorMatch(i, f) &&
    matchQ(f.q, i.resource_id, i.resource_arn, i.title, i.action, i.owner, creatorText(i.created_by))
  ).map((i) => ({ ...i, ids: [i.id] }));
  table(v, {
    key: "securityhub", rows,
    toolbar: `<input type="search" data-f="q" placeholder="Search resource, control, title…  ( / )" value="${esc(f.q || "")}">
      <select data-f="severity">${opts(SEV.filter((s) => all.some((i) => i.severity === s)), f.severity, "All severities")}</select>
      <select data-f="control">${opts(uniq(all.map((i) => i.action)), f.control, "All controls")}</select>
      <select data-f="rtype">${opts(uniq(all.map((i) => i.resource_type)), f.rtype, "All resource types")}</select>
      <select data-f="region">${opts(uniq(all.map((i) => i.region)), f.region, "All regions")}</select>
      <select data-f="owner">${opts(uniq(all.map((i) => i.owner)), f.owner, "All owners")}</select>
      ${creatorFilter(all, f)}
      <button class="btn" id="csv">Export CSV</button>`,
    cols: [
      { label: "Severity", sort: (r) => sevRank(r.severity), render: (r) => `<span class="sev ${r.severity}">${r.severity}</span>` },
      { label: "Control", sort: (r) => r.action, render: (r) => `<span class="mono">${esc(r.action)}</span>${r.fix ? ` <span class="pill blue" title="Can be fixed or deleted from this app">Fixable</span>` : ""}` },
      { label: "Finding", cls: "finding", sort: (r) => r.title, render: (r) => `<div class="ttl" title="${esc(r.title)}">${esc(r.title)}</div><div class="res-sub"><span class="mono">${esc(r.resource_id)}</span>${consoleLink(r.console_url)} <span class="faint">· ${esc(r.resource_type)}</span></div>` },
      { label: "Region", cls: "nw wide-only", sort: (r) => r.region, render: (r) => esc(r.region) },
      { label: "Owner", cls: "nw owner", sort: (r) => r.owner, render: ownerCell },
      creatorCol,
    ],
    onRow: openDrawer,
  });
  bindFilters(v, "securityhub");
  $("#csv", v).onclick = () => downloadCsv("security-hub.csv", rows.map((r) => ({ ...r, created_by: creatorText(r.created_by) })), ["severity", "action", "title", "resource_arn", "resource_type", "account_id", "region", "owner", "created_by", "status", "console_url"]);
}

function renderGd(v) {
  const rows = gd().map((i) => ({ ...i, ids: [i.id] }));
  table(v, {
    key: "guardduty", rows, toolbar: "",
    cols: [
      { label: "Severity", sort: (r) => sevRank(r.severity), render: (r) => `<span class="sev ${r.severity}">${r.severity}</span>` },
      { label: "Finding type", sort: (r) => r.action, render: (r) => `<span class="mono">${esc(r.action)}</span>` },
      { label: "Finding", cls: "finding", sort: (r) => r.title, render: (r) => `<div class="ttl" title="${esc(r.title)}">${esc(r.title)}</div><div class="res-sub mono">${esc(r.resource_id)}</div>` },
      { label: "Region", cls: "nw", sort: (r) => r.region, render: (r) => esc(r.region) },
      creatorCol,
      { label: "First seen", sort: (r) => r.first_seen, render: (r) => esc(r.first_seen.replace("T", " ").slice(0, 16)) },
      { label: "Status", sort: (r) => r.status, render: (r) => `<span class="pill">${esc(r.status)}</span>` },
    ],
    onRow: openDrawer, emptyText: "No GuardDuty findings in this report.",
  });
}

function downloadCsv(name, rows, cols) {
  const q = (v) => `"${String(v ?? "").replace(/"/g, '""')}"`;
  const text = [cols.join(","), ...rows.map((r) => cols.map((c) => q(r[c])).join(","))].join("\n");
  const a = document.createElement("a");
  a.href = URL.createObjectURL(new Blob([text], { type: "text/csv" }));
  a.download = name; a.click();
}

/* ---------- cleanup history ---------- */
const FIX_LABEL = { "terminate-instance": "EC2 instance terminated", "delete-ecs-service": "ECS service deleted", "delete-volume": "EBS volume deleted", "revoke-open-ingress": "Security group closed", "delete-eks-cluster": "EKS cluster deleted", "delete-ecs-cluster": "ECS cluster deleted" };
const FIX_SHORT = { "terminate-instance": "EC2 instance", "delete-ecs-service": "ECS service", "delete-volume": "EBS volume", "revoke-open-ingress": "security group", "delete-eks-cluster": "EKS cluster", "delete-ecs-cluster": "ECS cluster" };

function verifyCell(r) {
  const when = r.verified_at ? r.verified_at.replace("T", " ").slice(5, 16) : "";
  const m = { verified: ["green", "Verified gone"], "still-exists": ["red", "Still exists"], error: ["amber", "Check failed"] };
  if (r.fix === "revoke-open-ingress") m.verified = ["green", "Verified closed"], m["still-exists"] = ["red", "Open again"];
  const [c, t] = m[r.verify_status] || ["", "Not verified"];
  return `<span class="pill ${c}" title="${esc(r.verify_detail || "")}">${t}</span>${when ? `<div class="res-sub">${esc(when)}</div>` : ""}`;
}

async function loadHistory() {
  try { S.history = await api("/api/history"); } catch (e) { S.history = []; toast(e.message, "err"); }
  $("#b-hist").textContent = S.history.length || "";
  return S.history;
}

async function verifyHistory(ids) {
  const btn = $("#hverify");
  if (btn) { btn.disabled = true; btn.innerHTML = `<i class="spin"></i> Verifying…`; }
  try {
    const res = await api("/api/history/verify", { method: "POST", body: { ids } });
    const vals = Object.values(res);
    const n = (s) => vals.filter((x) => x.verify_status === s).length;
    toast(`Checked ${vals.length} in AWS: ${n("verified")} confirmed, ${n("still-exists")} still there${n("error") ? `, ${n("error")} failed` : ""}${n("skipped") ? `, ${n("skipped")} in another account` : ""}`, n("still-exists") || n("error") ? "err" : "ok");
  } catch (e) { toast(e.message, "err"); }
  await loadHistory();
  if (S.view === "history") render();
}

async function renderHistory(v) {
  if (!S.history) { v.innerHTML = `<div class="empty">Loading…</div>`; await loadHistory(); if (S.view !== "history") return; }
  const all = S.history;
  const f = S.filters.history || (S.filters.history = {});
  const rows = all.filter((r) =>
    (!f.fix || r.fix === f.fix) && (!f.vs || (f.vs === "none" ? !r.verify_status : r.verify_status === f.vs)) &&
    matchQ(f.q, r.resource_id, r.resource_arn, r.created_by, r.owner, r.identity, r.job_id, r.region)
  ).map((r) => ({ ...r, ids: ["h" + r.id] }));
  const saved = all.reduce((a, r) => a + (r.savings || 0), 0);
  const cnt = (st) => all.filter((r) => r.verify_status === st).length;
  const selected = rows.filter((r) => S.selected.has("h" + r.id));
  const kpis = `<div class="grid kpis" style="margin-bottom:16px">
    <div class="card pad kpi"><div class="label">Resources cleaned up</div><div class="value">${all.length}</div><div class="sub">${Object.entries(FIX_SHORT).map(([k, l]) => [l, all.filter((r) => r.fix === k).length]).filter(([, n]) => n).map(([l, n]) => `${n} ${n > 1 ? l + "s" : l}`).join(" · ") || "Nothing yet"}</div></div>
    <div class="card pad kpi"><div class="label">Monthly savings from deletions</div><div class="value">${money(saved)}<span class="faint" style="font-size:15px">/mo</span></div><div class="sub">Estimates from the report</div></div>
    <div class="card pad kpi"><div class="label">Verified in AWS</div><div class="value">${cnt("verified")}</div><div class="sub">${all.length - cnt("verified") - cnt("still-exists") - cnt("error")} not checked yet</div></div>
    <div class="card pad kpi"><div class="label">Needs attention</div><div class="value" style="color:${cnt("still-exists") ? "var(--red)" : "inherit"}">${cnt("still-exists") + cnt("error")}</div><div class="sub">${cnt("still-exists")} still exist or reopened · ${cnt("error")} check failed</div></div>
  </div>`;
  v.innerHTML = kpis + `<div id="htable"></div>`;
  table($("#htable", v), {
    key: "history", rows,
    selectable: () => true,
    emptyText: all.length ? "Nothing matches these filters." : "Nothing has been deleted or fixed yet. Completed changes appear here.",
    toolbar: `<input type="search" data-f="q" placeholder="Search resource, creator, job…  ( / )" value="${esc(f.q || "")}">
      <select data-f="fix">${opts([], "", "All changes")}${Object.entries(FIX_LABEL).map(([k, l]) => `<option value="${k}" ${f.fix === k ? "selected" : ""}>${l}</option>`).join("")}</select>
      <select data-f="vs"><option value="">Any verification</option>${[["none", "Not verified"], ["verified", "Verified"], ["still-exists", "Still exists"], ["error", "Check failed"]].map(([k, l]) => `<option value="${k}" ${f.vs === k ? "selected" : ""}>${l}</option>`).join("")}</select>
      <button class="btn primary" id="hverify" ${all.length ? "" : "disabled"}>${selected.length ? `Verify ${selected.length} selected in AWS` : "Verify all in AWS"}</button>
      <button class="btn" id="hcsv" ${all.length ? "" : "disabled"}>Export CSV</button>`,
    cols: [
      { label: "When (UTC)", cls: "nw", desc: true, sort: (r) => r.ts, render: (r) => `<span class="mono">${esc(r.ts.replace("T", " ").slice(0, 16))}</span>` },
      { label: "Resource", sort: (r) => r.resource_id, render: (r) => { const u = consoleUrlFor(r); return `<div class="res"><span class="mono">${esc(r.resource_id)}</span>${consoleLink(u)}</div><div class="res-sub">${esc([r.region, r.account_name || r.account_id].filter(Boolean).join(" · "))}</div>`; } },
      { label: "Change", sort: (r) => r.fix, render: (r) => `<div>${esc(FIX_LABEL[r.fix] || r.fix)}</div><div class="res-sub" title="${esc(r.detail)}">${esc(r.snapshot_id ? "Backup " + r.snapshot_id : r.detail || "")}</div>` },
      { label: "Created by", cls: "creator", sort: (r) => r.created_by || "~", render: (r) => r.created_by ? esc(r.created_by) : `<span class="faint">Unknown</span>` },
      { label: "Owner", cls: "nw owner wide-only", sort: (r) => r.owner, render: ownerCell },
      { label: "Done by", cls: "creator", sort: (r) => r.identity, render: (r) => `<span title="${esc(r.identity)}">${esc(shortIdentity(r.identity))}</span><div class="res-sub mono">Job ${esc(r.job_id)}</div>` },
      { label: "Savings/mo", cls: "num", desc: true, sort: (r) => r.savings || 0, render: (r) => r.savings ? money(r.savings) : `<span class="faint">–</span>` },
      { label: "Verification", sort: (r) => r.verify_status || "", render: verifyCell },
    ],
    onRow: openHistoryDrawer,
  });
  bindFilters($("#htable", v), "history");
  $("#hverify", v).onclick = () => verifyHistory(selected.length ? selected.map((r) => r.id) : null);
  $("#hcsv", v).onclick = () => downloadCsv("cleanup-history.csv", rows.map((r) => ({ ...r, change: FIX_LABEL[r.fix] })),
    ["ts", "change", "resource_id", "resource_arn", "account_id", "region", "created_by", "owner", "identity", "job_id", "savings", "snapshot_id", "verify_status", "verify_detail", "verified_at"]);
}

function shortIdentity(arn) {
  const p = (arn || "").split("/");
  return p.length > 1 ? p[p.length - 1] : arn || "";
}

function consoleUrlFor(r) {
  const reg = r.region;
  if (r.fix === "delete-volume") return `https://${reg}.console.aws.amazon.com/ec2/home?region=${reg}#VolumeDetails:volumeId=${encodeURIComponent(r.resource_id)}`;
  if (r.fix === "terminate-instance") return `https://${reg}.console.aws.amazon.com/ec2/home?region=${reg}#InstanceDetails:instanceId=${encodeURIComponent(r.resource_id)}`;
  if (r.fix === "delete-ecs-service") { const p = (r.resource_arn || "").split(":").slice(5).join(":").split("/"); return p.length >= 3 ? `https://${reg}.console.aws.amazon.com/ecs/v2/clusters/${encodeURIComponent(p[1])}/services/${encodeURIComponent(p[2])}?region=${reg}` : ""; }
  if (r.fix === "revoke-open-ingress") return `https://${reg}.console.aws.amazon.com/ec2/home?region=${reg}#SecurityGroup:groupId=${encodeURIComponent(r.resource_id)}`;
  if (r.fix === "delete-eks-cluster") return `https://${reg}.console.aws.amazon.com/eks/home?region=${reg}#/clusters/${encodeURIComponent(r.resource_id)}`;
  if (r.fix === "delete-ecs-cluster") return `https://${reg}.console.aws.amazon.com/ecs/v2/clusters/${encodeURIComponent(r.resource_id)}?region=${reg}`;
  return "";
}

function openHistoryDrawer(r) {
  const kv = (k, val) => (val ? `<dt>${k}</dt><dd>${val}</dd>` : "");
  const ct = `https://${r.region}.console.aws.amazon.com/cloudtrailv2/home?region=${r.region}#/events?ResourceName=${encodeURIComponent(r.resource_id)}`;
  $("#drawer-body").innerHTML = `
    <button class="btn ghost icon close" id="dclose" title="Close (Esc)">✕</button>
    <div class="faint" style="font-size:12px;margin-bottom:4px">${esc(FIX_LABEL[r.fix] || r.fix)}</div>
    <h2 class="mono">${esc(r.resource_id)}</h2>
    <div>${verifyCell(r)}</div>
    <dl class="kv">
      ${kv("When", esc(r.ts.replace("T", " ").replace("Z", " UTC")))}
      ${kv("Result", esc(r.detail))}
      ${kv("Account", `${esc(r.account_name)} (${esc(r.account_id)})`)}
      ${kv("Region", esc(r.region))}
      ${kv("Created by", esc(r.created_by || "Unknown"))}
      ${kv("Owner tag", ownerCell(r))}
      ${kv("Done by", `<span class="mono">${esc(r.identity)}</span>`)}
      ${kv("Job", `<span class="mono">${esc(r.job_id)}</span>`)}
      ${r.savings ? kv("Savings", money(r.savings) + "/mo") : ""}
      ${kv("Backup snapshot", r.snapshot_id ? `<span class="mono">${esc(r.snapshot_id)}</span>` : "")}
      ${kv("ARN", `<span class="mono">${esc(r.resource_arn)}</span>`)}
      ${r.verify_status ? kv("Last verification", `${esc(r.verify_detail)}<div class="faint">${esc((r.verified_at || "").replace("T", " ").replace("Z", " UTC"))}</div>`) : ""}
    </dl>
    ${r.restore_command ? `<h3>Restore the removed rules</h3><pre class="cmd">${esc(r.restore_command)}</pre><button class="btn sm" id="hcopy">Copy command</button>` : ""}
    ${r.snapshot_id ? `<div class="notice info">To get the data back, create a new volume from snapshot ${esc(r.snapshot_id)} in EC2 > Snapshots > Actions > Create volume from snapshot.</div>` : ""}
    <div style="display:flex;gap:8px;margin-top:16px;flex-wrap:wrap">
      <button class="btn primary" id="hv1">Verify in AWS</button>
      <a class="btn" href="${esc(consoleUrlFor(r))}" target="_blank" rel="noopener">Open in AWS console ↗</a>
      <a class="btn ghost" href="${esc(ct)}" target="_blank" rel="noopener">View in CloudTrail ↗</a>
      <button class="btn ghost" id="hlog">Show steps in activity log</button>
    </div>`;
  $("#drawer").classList.remove("hidden");
  $("#dclose").onclick = closeDrawer;
  if ($("#hcopy")) $("#hcopy").onclick = () => { navigator.clipboard.writeText(r.restore_command); toast("Copied"); };
  $("#hv1").onclick = async () => { await verifyHistory([r.id]); const nr = S.history.find((x) => x.id === r.id); if (nr) openHistoryDrawer({ ...nr, ids: ["h" + nr.id] }); };
  $("#hlog").onclick = () => { S.filters.activity = { q: r.job_id }; go("activity"); };
}

/* ---------- activity + reports ---------- */
async function renderActivity(v) {
  v.innerHTML = `<div class="empty">Loading…</div>`;
  const rows = (await api("/api/audit")).map((r) => ({ ...r, ids: [] }));
  if (S.view !== "activity") return;
  const f = S.filters.activity || (S.filters.activity = {});
  const filtered = rows.filter((r) => (f.mode !== "real" || !r.dry_run) && (f.mode !== "dry" || r.dry_run) && matchQ(f.q, r.resource, r.action, r.result, r.detail, r.job_id));
  table(v, {
    key: "activity", rows: filtered,
    toolbar: `<input type="search" data-f="q" placeholder="Search resource, job, result…" value="${esc(f.q || "")}">
      ${seg("mode", f.mode, [["", "All"], ["real", "Real changes"], ["dry", "Dry runs"]])}
      <a class="btn" href="/api/audit.csv">Export CSV</a>`,
    cols: [
      { label: "Time (UTC)", sort: (r) => r.ts, desc: true, render: (r) => `<span class="mono">${esc(r.ts.replace("T", " ").replace("Z", ""))}</span>` },
      { label: "Job", sort: (r) => r.job_id, render: (r) => `<span class="mono">${esc(r.job_id)}</span>${r.dry_run ? ` <span class="pill blue">Dry run</span>` : ""}` },
      { label: "Resource", sort: (r) => r.resource, render: (r) => `<span class="mono">${esc(r.resource.split(/[/:]/).pop())}</span><div class="res-sub">${esc(r.region)}</div>` },
      { label: "Step", sort: (r) => r.action, render: (r) => esc(r.action) },
      { label: "Result", sort: (r) => r.result, render: (r) => `<span class="pill ${/fail|blocked/.test(r.result) ? "red" : /ok|would|completed|saved|ready/.test(r.result) ? "green" : ""}">${esc(r.result)}</span>` },
      { label: "Detail", render: (r) => `<div class="res-sub" title="${esc(r.detail)}">${esc(r.detail)}</div>` },
    ],
    onRow: (r) => openAuditDrawer(r),
    emptyText: "Nothing has been run yet.",
  });
  bindFilters(v, "activity");
}

function renderReports(v) {
  v.innerHTML = `<div class="toolbar"><span class="spacer"></span><button class="btn primary" id="imp2">Import report</button></div>
  <div class="tablewrap"><table><thead><tr><th>Report</th><th>Generated (UTC)</th><th>Imported</th><th>Accounts</th><th class="num">Cost</th><th class="num">Security Hub</th><th class="num">GuardDuty</th><th></th></tr></thead><tbody>
  ${S.reports.map((r) => `<tr data-id="${r.id}" class="${r.id === S.reportId ? "sel" : ""}"><td><b>${esc(r.title)}</b><div class="res-sub">${esc(r.filename)}</div></td><td class="nw">${esc(r.generated)}</td><td class="nw">${esc(r.imported_at.replace("T", " ").replace("Z", "").slice(0, 16))}</td><td class="nw">${esc(Object.values(r.accounts).join(", "))}</td><td class="num">${r.counts.cost}</td><td class="num">${r.counts.securityhub}</td><td class="num">${r.counts.guardduty}</td>
  <td class="num nw">${r.id === S.reportId ? `<span class="pill blue">Current</span>` : `<button class="btn sm" data-open="${r.id}">Open</button>`} <button class="btn sm ghost" data-del="${r.id}" title="Remove from this app. Does not touch AWS.">Remove</button></td></tr>`).join("")}
  </tbody></table></div>`;
  $("#imp2").onclick = () => $("#file").click();
  $$("[data-open]", v).forEach((b) => (b.onclick = async (e) => { e.stopPropagation(); S.reportId = +b.dataset.open; renderReportCard(); await loadItems(); go("overview"); }));
  $$("[data-del]", v).forEach((b) => (b.onclick = async (e) => {
    e.stopPropagation();
    if (!confirm("Remove this report from the app? Nothing in AWS is changed, and the activity log is kept.")) return;
    await api(`/api/reports/${b.dataset.del}`, { method: "DELETE" });
    await loadReports();
    render();
  }));
}

/* ---------- drawer ---------- */
function openDrawer(it, group) {
  const l = it.live || group?.live;
  const kv = (k, val) => (val ? `<dt>${k}</dt><dd>${val}</dd>` : "");
  const tags = l?.tags && Object.keys(l.tags).length ? Object.entries(l.tags).map(([k, x]) => `<span class="chip">${esc(k)}=${esc(x)}</span>`).join("") : "";
  const ids = group ? group.ids : [it.id];
  const canAct = it.actionable && !isDone(it);
  $("#drawer-body").innerHTML = `
    <button class="btn ghost icon close" id="dclose" title="Close (Esc)">✕</button>
    <div class="faint" style="font-size:12px;margin-bottom:4px">${{ cost: "Cost Optimization Hub", securityhub: "Security Hub", guardduty: "GuardDuty" }[it.source]}</div>
    <h2 class="mono">${esc(it.resource_id)}</h2>
    <div>${it.severity && it.source !== "cost" ? `<span class="sev ${it.severity}">${it.severity}</span> ` : ""}${it.actionable ? liveCell(l, it.app_state) : `<span class="pill">Review only</span>`}</div>
    <dl class="kv">
      ${kv("Title", esc(it.title))}
      ${kv("Recommendation", esc(it.recommendation))}
      ${group ? kv("Failed controls", group.controls.map((c) => `<span class="chip">${esc(c)}</span>`).join("")) : it.source === "cost" ? "" : kv(it.source === "guardduty" ? "Finding type" : "Control", `<span class="mono">${esc(it.action)}</span>`)}
      ${it.source === "cost" ? kv("Est. savings", money(it.savings) + "/mo" + (it.beyond_report ? ` if resized<div class="faint">Current cost ${money(it.monthly_cost)}/mo, saved in full if deleted</div>` : "")) : ""}
      ${kv("Account", `${esc(it.account_name)} (${esc(it.account_id)})`)}
      ${kv("Region", esc(it.region))}
      ${kv("Owner tag", ownerCell(it))}
      ${kv("Created by", creatorCell(it.created_by || group?.created_by))}
      ${kv("Report status", esc(it.status))}
      ${kv("First seen", esc(it.first_seen))}
      ${kv("ARN", `<span class="mono">${esc(it.resource_arn)}</span>`)}
      ${l ? kv("Live check", `${esc(l.detail || "")}<div class="faint">Checked ${esc((l.checked_at || "").replace("T", " ").replace("Z", " UTC"))}</div>`) : ""}
      ${l?.size_gb ? kv("Volume", `${l.size_gb} GiB ${esc(l.volume_type)} · ${esc(l.state)}`) : ""}
      ${l?.instance_type ? kv("Instance", `${esc(l.instance_type)} · ${esc(l.state)}${l.launch_time ? `<div class="faint">Launched ${esc(String(l.launch_time).slice(0, 16))}</div>` : ""}`) : ""}
      ${l?.volumes?.length ? kv("Volumes", l.volumes.map(esc).join(", ")) : ""}
      ${l?.running != null ? kv("Service", `${l.running}/${l.desired} tasks · ${esc(l.launch_type)}${l.size ? " · " + esc(l.size) : ""}<div class="faint">Cluster ${esc(l.cluster)} · ${esc(l.task_definition)}</div>`) : ""}
      ${l?.attachments?.length ? kv("Attached to", l.attachments.map((a) => `${esc(a.instance_id)} (${esc(a.instance_state)})`).join(", ")) : ""}
      ${l?.open_rules?.length ? kv("Open rules", l.open_rules.map(esc).join("<br>")) : ""}
      ${kv("Tags", tags)}
      ${it.app_note ? kv("Note", esc(it.app_note)) : ""}
      ${it.extra?.recommendation_id ? kv("Recommendation ID", `<span class="mono">${esc(it.extra.recommendation_id)}</span>`) : ""}
    </dl>
    ${it.beyond_report ? `<div class="notice">The report recommends <b>${esc(it.action)}</b>${it.recommendation ? ` to ${esc(it.recommendation)}` : ""}, not deletion. You can still ${it.fix === "terminate-instance" ? "terminate" : "delete"} it here; the app asks you to confirm that separately.</div>` : ""}
    ${it.description ? `<div class="desc">${esc(it.description)}</div>` : ""}
    <div style="display:flex;gap:8px;margin-top:14px;flex-wrap:wrap">
      ${it.console_url ? `<a class="btn" href="${esc(it.console_url)}" target="_blank" rel="noopener">Open in AWS console ↗</a>` : ""}
      ${it.cloudtrail_url ? `<a class="btn ghost" href="${esc(it.cloudtrail_url)}" target="_blank" rel="noopener" title="CloudTrail event history for this resource (last 90 days)">View in CloudTrail ↗</a>` : ""}
    </div>
    ${it.manual ? `<div class="manual"><h3>${esc(it.manual.title)}</h3><ol>${it.manual.steps.map((x) => `<li>${esc(x)}</li>`).join("")}</ol>
      <div class="muted" style="font-size:12.5px;margin:8px 0 4px">Or with the AWS CLI:</div><pre class="cmd">${esc(it.manual.cli)}</pre><button class="btn sm" id="dcopy">Copy commands</button></div>` : ""}
    <div style="display:flex;gap:8px;margin-top:18px;flex-wrap:wrap">
      ${canAct ? `<button class="btn" id="dcheck">Check live</button>` : ""}
      ${canAct && it.app_state !== "kept" ? `<button class="btn" id="dsel">${ids.every((i) => S.selected.has(i)) ? "Unselect" : "Select"}</button><button class="btn ghost" id="dkeep">Mark keep</button>` : ""}
      ${it.app_state === "kept" ? `<button class="btn" id="dunkeep">Unmark keep</button>` : ""}
      ${it.fix && it.source === "securityhub" && !["sg", "clusters"].includes(S.view) ? `<button class="btn" id="dgo">Go to ${CLUSTER_FIXES.includes(it.fix) ? "Clusters" : "Open security groups"}</button>` : ""}
    </div>`;
  $("#drawer").classList.remove("hidden");
  $("#dclose").onclick = closeDrawer;
  const ref = () => openDrawer(S.byId.get(it.id), group && sgGroups().find((g) => g.key === group.key));
  if ($("#dcheck")) $("#dcheck").onclick = async () => { await checkLive(ids); ref(); };
  if ($("#dsel")) $("#dsel").onclick = () => { const on = !ids.every((i) => S.selected.has(i)); ids.forEach((i) => (on ? S.selected.add(i) : S.selected.delete(i))); render(); ref(); };
  if ($("#dkeep")) $("#dkeep").onclick = async () => { await setKeep(ids, true); ref(); };
  if ($("#dunkeep")) $("#dunkeep").onclick = async () => { await setKeep(ids, false); ref(); };
  if ($("#dgo")) $("#dgo").onclick = () => go(CLUSTER_FIXES.includes(it.fix) ? "clusters" : "sg");
  if ($("#dcopy")) $("#dcopy").onclick = () => { navigator.clipboard.writeText(it.manual.cli); toast("Copied"); };
}

function openAuditDrawer(r) {
  let detail = esc(r.detail);
  let restore = "";
  try { const j = JSON.parse(r.detail); if (j.restore_command) { restore = j.restore_command; detail = `${j.rules.length} rule(s) saved before removal.`; } } catch { /* plain text */ }
  $("#drawer-body").innerHTML = `<button class="btn ghost icon close" id="dclose">✕</button>
    <div class="faint" style="font-size:12px">Activity</div><h2>${esc(r.action)} · ${esc(r.result)}</h2>
    <dl class="kv">
      <dt>Time (UTC)</dt><dd class="mono">${esc(r.ts)}</dd><dt>Job</dt><dd class="mono">${esc(r.job_id)} ${r.dry_run ? "(dry run)" : ""}</dd>
      <dt>Signed in as</dt><dd class="mono">${esc(r.identity)}</dd><dt>Account</dt><dd>${esc(r.account_id)}</dd><dt>Region</dt><dd>${esc(r.region)}</dd>
      <dt>Resource</dt><dd class="mono">${esc(r.resource)}</dd><dt>Detail</dt><dd>${detail}</dd>
    </dl>
    ${restore ? `<h3>Restore these rules</h3><pre class="cmd">${esc(restore)}</pre><button class="btn" id="copy">Copy command</button>` : ""}`;
  $("#drawer").classList.remove("hidden");
  $("#dclose").onclick = closeDrawer;
  if ($("#copy")) $("#copy").onclick = () => { navigator.clipboard.writeText(restore); toast("Copied"); };
}

function closeDrawer() { $("#drawer").classList.add("hidden"); }

/* ---------- selection actions ---------- */
function selectedItems() { return [...S.selected].map((id) => S.byId.get(id)).filter(Boolean); }

function updateSelbar() {
  const its = selectedItems();
  const bar = $("#selbar");
  if (!its.length || !["cost", "sg", "clusters", "overview"].includes(S.view)) { bar.classList.add("hidden"); return; }
  bar.classList.remove("hidden");
  const res = uniqueResources(its);
  const parts = [];
  const byKind = {};
  for (const r of res) { const k = KIND[r.fix][0]; byKind[k] = (byKind[k] || 0) + 1; }
  for (const [k, n] of Object.entries(byKind)) {
    const fix = Object.keys(KIND).find((f) => KIND[f][0] === k);
    parts.push(`${n} ${n > 1 ? KIND[fix][1] : k}`);
  }
  const value = res.reduce((a, r) => a + itemValue(r), 0);
  if (value) parts.push(`${money(value)}/mo`);
  $("#sel-count").textContent = res.length;
  $("#sel-sub").textContent = parts.join(" · ");
}

async function checkLive(ids) {
  try {
    const res = await api(`/api/reports/${S.reportId}/check`, { method: "POST", body: { ids } });
    // Count each resource once (one security group can have several findings).
    const per = new Map();
    for (const [id, r] of Object.entries(res)) { const it = S.byId.get(id); per.set(it ? it.region + it.resource_arn : id, r); }
    const n = per.size;
    const counts = {};
    [...per.values()].forEach((r) => (counts[r.live] = (counts[r.live] || 0) + 1));
    toast(`Checked ${n} in AWS: ` + Object.entries(counts).map(([k, c]) => `${c} ${k}`).join(", "), "ok");
    await refreshItems();
    return res;
  } catch (e) { toast(e.message, "err"); throw e; }
}

async function setKeep(ids, keep) {
  let note = "";
  if (keep) { note = prompt("Why keep these? (optional, shown to anyone reviewing next week's report)") ?? null; if (note === null) return; }
  await api(`/api/reports/${S.reportId}/state`, { method: "POST", body: { ids, state: keep ? "kept" : "", note } });
  if (keep) ids.forEach((i) => S.selected.delete(i));
  toast(keep ? "Marked keep. They will stay protected in future reports too." : "Keep removed", "ok");
  await refreshItems();
}

/* ---------- run modal ---------- */
const runOpts = { dry_run: true, snapshot: true, detach_stopped: false, keep_web_ports: true, allow_beyond_report: false };

async function openRun(ids) {
  ids = ids || [...S.selected];
  const its = ids.map((id) => S.byId.get(id)).filter(Boolean);
  if (!its.length) return;
  runOpts.allow_beyond_report = false;  // ask again every time
  $("#modal").classList.remove("hidden");
  $("#modal-body").innerHTML = `<div class="modal-head"><h2>Checking ${its.length} item(s) in AWS…</h2></div><div class="modal-body"><div class="progress"><div style="width:40%"></div></div></div>`;
  try { await checkLive(ids); } catch { /* shown in table */ }
  drawRun(ids);
}

const KIND = {
  "delete-volume": ["volume", "volumes", "Volumes to delete"],
  "terminate-instance": ["instance", "instances", "Instances to terminate"],
  "delete-ecs-service": ["ECS service", "ECS services", "ECS services to delete"],
  "revoke-open-ingress": ["security group", "security groups", "Security groups to close"],
  "delete-eks-cluster": ["cluster", "clusters", "Clusters to delete"],
  "delete-ecs-cluster": ["cluster", "clusters", "Clusters to delete"],
};
const FIX_ORDER = ["delete-volume", "terminate-instance", "delete-ecs-service", "revoke-open-ingress", "delete-eks-cluster", "delete-ecs-cluster"];
// Monthly amount saved by removing it: the report's savings for delete recommendations,
// the full current monthly cost for resources the report only suggests resizing.
const itemValue = (i) => (i.beyond_report ? i.monthly_cost || 0 : i.savings || 0);

/* One row per resource: an instance can appear twice (Rightsize and MigrateToGraviton). */
function uniqueResources(its) {
  const m = new Map();
  for (const i of its) {
    const k = i.fix + "|" + i.region + "|" + i.resource_arn;
    if (!m.has(k)) m.set(k, { ...i, recs: [] });
    m.get(k).recs.push(`${i.action}${i.recommendation ? " to " + i.recommendation : ""}`);
  }
  return [...m.values()].sort((x, y) => FIX_ORDER.indexOf(x.fix) - FIX_ORDER.indexOf(y.fix));
}

function drawRun(ids) {
  const its = ids.map((id) => S.byId.get(id)).filter(Boolean);
  const rowsFor = uniqueResources(its);
  const status = (i) => i.live?.live || "unknown";
  const vols = rowsFor.filter((i) => i.fix === "delete-volume");
  const insts = rowsFor.filter((i) => i.fix === "terminate-instance");
  const sgs = rowsFor.filter((i) => i.fix === "revoke-open-ingress");
  const cls = rowsFor.filter((i) => CLUSTER_FIXES.includes(i.fix));
  const svcs = rowsFor.filter((i) => i.fix === "delete-ecs-service");
  const beyond = rowsFor.filter((i) => i.beyond_report);
  const changeText = (i) => i.fix === "delete-volume" ? (runOpts.snapshot ? "Snapshot, then delete" : "Delete") + (status(i) === "attached" ? " (detach first)" : "")
    : i.fix === "terminate-instance" ? (runOpts.snapshot ? "Snapshot volumes, then terminate" : "Terminate")
    : i.fix === "delete-ecs-service" ? "Scale to 0, then delete service"
    : i.fix === "revoke-open-ingress" ? "Remove open inbound rules"
    : i.fix === "delete-eks-cluster" ? `Delete ${(i.live?.nodegroups || []).length} node group(s)${(i.live?.fargate_profiles || []).length ? ` and ${i.live.fargate_profiles.length} Fargate profile(s)` : ""}, then the EKS cluster`
    : `Delete ${(i.live?.services || []).length} service(s), then the ECS cluster`;
  const okState = (i) => status(i) === "ready" || (status(i) === "attached" && runOpts.detach_stopped && i.live?.attachments?.[0]?.instance_state === "stopped");
  const willAct = (i) => okState(i) && (!i.beyond_report || runOpts.allow_beyond_report);
  const acting = rowsFor.filter(willAct);
  const skipped = rowsFor.length - acting.length;
  const savings = acting.reduce((a, i) => a + itemValue(i), 0);
  const attached = vols.filter((i) => status(i) === "attached");
  const dry = runOpts.dry_run;
  const opt = (k, t, d, show = true) => show ? `<label class="opt ${runOpts[k] ? "on" : ""}"><input type="checkbox" data-o="${k}" ${runOpts[k] ? "checked" : ""}><div><div class="t">${t}</div><div class="d">${d}</div></div></label>` : "";
  const box = (list, fix) => list.length ? `<div class="s"><div class="v">${acting.filter((i) => list.includes(i)).length} <span class="of">of ${list.length}</span></div><div class="l">${KIND[fix][2]}</div></div>` : "";

  $("#modal-body").innerHTML = `
    <div class="modal-head"><h2>${dry ? "Dry run" : "Run"}: ${acting.length} change${acting.length === 1 ? "" : "s"}</h2>
      <div class="muted" style="margin-top:4px">Signed in as <span class="mono">${esc(S.identity?.arn || "unknown")}</span></div></div>
    <div class="modal-body">
      <div class="summary">
        ${box(vols, "delete-volume")}${box(insts, "terminate-instance")}${box(svcs, "delete-ecs-service")}${box(sgs, "revoke-open-ingress")}${box(cls, "delete-eks-cluster")}
        ${savings ? `<div class="s"><div class="v">${money(savings)}</div><div class="l">Monthly savings (est.)</div></div>` : ""}
        <div class="s"><div class="v">${skipped}</div><div class="l">Skipped (see status)</div></div>
      </div>
      <div class="dry ${dry ? "" : "real"}">
        <div><b>${dry ? "Dry run is on" : "Dry run is off: this will change AWS"}</b><div class="muted" style="font-size:12.5px">${dry ? "AWS checks permissions and state for every step. Nothing is changed." : "Every listed change is carried out for real."}</div></div>
        <label class="switch" title="Dry run"><input type="checkbox" id="o-dry" ${dry ? "checked" : ""}><span></span></label>
      </div>
      ${beyond.length ? `<div class="beyond ${runOpts.allow_beyond_report ? "on" : ""}">
        <div class="beyond-head">⚠ ${beyond.length} selected ${beyond.length === 1 ? "resource is" : "resources are"} not recommended for deletion</div>
        <div class="beyond-body">CloudOps recommended resizing ${beyond.length === 1 ? "this" : "these"}, not removing ${beyond.length === 1 ? "it" : "them"}:
          <ul>${beyond.map((i) => `<li><span class="mono">${esc(i.resource_id)}</span>: ${esc(i.recs.join("; "))}${i.monthly_cost ? ` (costs about ${money(i.monthly_cost)}/mo)` : ""}</li>`).join("")}</ul>
          Terminating an instance or deleting a service stops whatever runs on it and cannot be undone. Check with the owner or creator first.</div>
        <label class="beyond-ok"><input type="checkbox" data-o="allow_beyond_report" ${runOpts.allow_beyond_report ? "checked" : ""}> I understand. Include ${beyond.length === 1 ? "it" : "them"} anyway.</label>
      </div>` : ""}
      <div class="opts">
        ${opt("snapshot", "Snapshot volumes first", "Volumes, and the volumes of instances being terminated, are snapshotted. Nothing is removed until the snapshots complete.", vols.length || insts.length)}
        ${opt("detach_stopped", "Detach from stopped instances", `${attached.length} selected volume(s) are attached. Only volumes on stopped instances are detached; running ones are always skipped.`, attached.length)}
        ${opt("keep_web_ports", "Leave ports 80 and 443 open", "Public web traffic rules are kept. Turn off to remove every internet-open inbound rule.", sgs.length)}
      </div>
      ${!runOpts.snapshot && (vols.length || insts.length) ? `<div class="notice">Without snapshots, deleted volume data cannot be recovered.</div>` : ""}
      ${cls.length || svcs.length ? `<div class="notice">Deleting ${cls.length ? "clusters" : ""}${cls.length && svcs.length ? " and " : ""}${svcs.length ? "ECS services" : ""} cannot be undone. EKS and ECS have no AWS dry run, so a dry run here shows the plan without checking permissions.${cls.length ? " Deleting an EKS cluster usually takes 10 to 20 minutes." : ""}</div>` : ""}
      ${!acting.length ? `<div class="notice info">Nothing to change${beyond.length && !runOpts.allow_beyond_report ? " yet: tick the box above to include resources the report only recommends resizing, or" : ":"} every other selected resource is already gone, attached, protected or could not be checked. See Live status below.</div>` : ""}
      ${S.identity && !S.identity.ok ? `<div class="notice">You are not signed in to AWS: ${esc(S.identity.error || "")}</div>` : ""}
      <table class="small-table"><thead><tr><th>Resource</th><th>Change</th><th>Region</th><th>Live status</th><th>Detail</th></tr></thead><tbody>
        ${rowsFor.map((i) => `<tr class="${willAct(i) ? "" : "dim"}"><td><span class="mono">${esc(i.resource_id)}</span>${i.beyond_report ? `<div><span class="pill amber" title="${esc(i.recs.join("; "))}">Not a delete recommendation</span></div>` : ""}</td><td>${esc(changeText(i))}</td><td class="nw">${esc(i.region)}</td><td>${liveCell(i.live, i.app_state)}</td><td class="res-sub" title="${esc(i.live?.detail || "")}">${esc(i.live?.detail || "")}</td></tr>`).join("")}
      </tbody></table>
    </div>
    <div class="modal-foot">
      <button class="btn ghost" id="m-cancel">Cancel</button>
      <div style="display:flex;gap:8px;align-items:center">
        ${dry ? "" : `<span class="muted">Type <b>DELETE</b> to confirm</span><input type="text" class="confirm-input" id="m-confirm" autocomplete="off">`}
        <button class="btn ${dry ? "primary" : "danger"}" id="m-run" ${dry && acting.length ? "" : "disabled"}>${dry ? `Start dry run (${acting.length})` : `Change ${acting.length} resource${acting.length === 1 ? "" : "s"}`}</button>
      </div>
    </div>`;

  $("#o-dry").onchange = (e) => { runOpts.dry_run = e.target.checked; drawRun(ids); };
  $$("[data-o]").forEach((c) => (c.onchange = () => { runOpts[c.dataset.o] = c.checked; drawRun(ids); }));
  $("#m-cancel").onclick = closeModal;
  const btn = $("#m-run");
  const confirmEl = $("#m-confirm");
  if (confirmEl) { confirmEl.oninput = () => (btn.disabled = !(acting.length && confirmEl.value.trim().toUpperCase() === "DELETE")); confirmEl.focus(); }
  const runIds = acting.flatMap((i) => its.filter((x) => x.fix === i.fix && x.region === i.region && x.resource_arn === i.resource_arn).map((x) => x.id));
  btn.onclick = () => startJob(runIds, ids, confirmEl?.value.trim().toUpperCase() || "");
}

async function startJob(runIds, allIds, confirmWord) {
  try {
    const { job_id } = await api(`/api/reports/${S.reportId}/execute`, { method: "POST", body: { ids: runIds, ...runOpts, confirm: confirmWord } });
    watchJob(job_id, allIds);
  } catch (e) { toast(e.message, "err"); }
}

async function watchJob(jobId, allIds) {
  const job = await api(`/api/jobs/${jobId}`);
  // One row per resource (a security group can come from several findings).
  const seen = new Set();
  const rows = job.items.filter((i) => { const k = i.resource_id + i.region; if (seen.has(k)) return false; seen.add(k); return true; });
  const total = rows.length;
  const doneN = rows.filter((i) => !["queued", "running"].includes(i.status)).length;
  const okStates = ["deleted", "fixed", "would-delete", "would-fix"];
  const ok = rows.filter((i) => okStates.includes(i.status)).length;
  const finished = job.state === "done";
  const pill = (s) => `<span class="pill ${okStates.includes(s) ? "green" : s === "failed" ? "red" : s === "blocked" ? "amber" : s === "running" ? "blue" : ""}">${esc(s)}</span>`;
  $("#modal-body").innerHTML = `
    <div class="modal-head"><h2>${job.dry_run ? "Dry run" : "Run"} ${finished ? "finished" : "in progress…"}</h2><div class="muted">Job <span class="mono">${esc(job.id)}</span></div></div>
    <div class="modal-body">
      <div class="progress"><div style="width:${(doneN / total) * 100}%"></div></div>
      <div class="muted" style="margin-bottom:10px">${doneN} of ${total} done · ${ok} ${job.dry_run ? "would succeed" : "succeeded"} · ${rows.filter((i) => i.status === "failed").length} failed · ${rows.filter((i) => ["blocked", "gone"].includes(i.status)).length} skipped</div>
      ${!job.dry_run && job.opts.snapshot ? `<div class="notice info">Volumes are deleted only after their snapshot completes. Large volumes can take several minutes.</div>` : ""}
      <table class="small-table"><thead><tr><th>Resource</th><th>Status</th><th>Detail</th></tr></thead><tbody>
      ${rows.map((i) => `<tr><td class="mono">${esc(i.resource_id)}<div class="res-sub">${esc(i.region)}</div></td><td>${pill(i.status)}</td><td>${esc(i.detail || (i.steps.at(-1) ? `${i.steps.at(-1).action}: ${i.steps.at(-1).result}` : ""))}${i.snapshot_id ? `<div class="res-sub">Snapshot ${esc(i.snapshot_id)}</div>` : ""}</td></tr>`).join("")}
      </tbody></table>
    </div>
    <div class="modal-foot"><button class="btn ghost" id="m-close">${finished ? "Close" : "Hide (keeps running)"}</button>
      <div>${finished && job.dry_run && ok ? `<button class="btn danger" id="m-real">Continue to real run…</button>` : ""}<a class="btn" href="#activity" id="m-log">View activity log</a></div></div>`;
  $("#m-close").onclick = closeModal;
  $("#m-log").onclick = () => { closeModal(); go("activity"); };
  if ($("#m-real")) $("#m-real").onclick = () => { runOpts.dry_run = false; drawRun(allIds); };
  if (!finished) setTimeout(() => { if (!$("#modal").classList.contains("hidden")) watchJob(jobId, allIds); else pollQuiet(jobId); }, 1200);
  else {
    if (!job.dry_run) {
      job.items.filter((i) => ["deleted", "fixed", "gone"].includes(i.status)).forEach((i) => S.selected.delete(i.id));
      toast(`Done: ${ok} of ${total} changed. See Cleanup history.`, "ok");
      S.history = null;
      loadHistory();
    }
    await refreshItems();
  }
}

async function pollQuiet(jobId) {
  const job = await api(`/api/jobs/${jobId}`);
  if (job.state !== "done") { setTimeout(() => pollQuiet(jobId), 2000); return; }
  toast(`Job ${jobId} finished. See the activity log.`, "ok");
  refreshItems();
}

function closeModal() { $("#modal").classList.add("hidden"); }

/* ---------- wiring ---------- */
function wire() {
  $$("#nav a").forEach((a) => (a.onclick = () => { if (a.dataset.view === "history") S.history = null; go(a.dataset.view); }));
  $("#import-btn").onclick = () => $("#file").click();
  $("#file").onchange = (e) => { importFile(e.target.files[0]); e.target.value = ""; };
  $("#refresh-id").onclick = loadIdentity;
  $("#scan").onclick = () => {};
  $("#profile").onchange = async (e) => {
    try { S.identity = await api("/api/profile", { method: "POST", body: { profile: e.target.value } }); renderIdentity(); await refreshItems(); startCreatorScan(); }
    catch (err) { toast(err.message, "err"); }
  };
  $("#sel-clear").onclick = () => { S.selected.clear(); render(); };
  $("#sel-check").onclick = () => checkLive([...S.selected]);
  $("#sel-keep").onclick = () => setKeep([...S.selected], true);
  $("#sel-unkeep").onclick = () => setKeep([...S.selected], false);
  $("#sel-run").onclick = () => openRun();
  $("#modal").onclick = (e) => { if (e.target.id === "modal") closeModal(); };

  let depth = 0;
  window.addEventListener("dragenter", (e) => { if (e.dataTransfer?.types.includes("Files")) { depth++; $("#dropzone").classList.remove("hidden"); } });
  window.addEventListener("dragleave", () => { if (--depth <= 0) { depth = 0; $("#dropzone").classList.add("hidden"); } });
  window.addEventListener("dragover", (e) => e.preventDefault());
  window.addEventListener("drop", (e) => { e.preventDefault(); depth = 0; $("#dropzone").classList.add("hidden"); importFile(e.dataTransfer.files[0]); });

  document.addEventListener("keydown", (e) => {
    if (e.key === "Escape") { if (!$("#modal").classList.contains("hidden")) closeModal(); else closeDrawer(); }
    if (e.key === "/" && !/INPUT|SELECT|TEXTAREA/.test(document.activeElement.tagName)) { const q = $("#view input[type=search]"); if (q) { e.preventDefault(); q.focus(); } }
  });
}

(async function init() {
  wire();
  const v = location.hash.slice(1);
  S.view = TITLES[v] ? v : "overview";
  $$("#nav a").forEach((a) => a.classList.toggle("active", a.dataset.view === S.view));
  loadIdentity();
  loadHistory();
  await loadReports();
})();
