import { createActivity } from "./activity.js";

let csrf = null;
let workspace = null;
let lastSeq = 0;
let section = "activity";
let stream;
let reconnect;

async function api(path, opts = {}) {
  const res = await fetch(path, {
    ...opts,
    headers: { "Content-Type": "application/json", "X-Coord-CSRF": csrf || "", ...opts.headers },
    credentials: "same-origin",
  });
  if (!res.ok) throw new Error(await res.text());
  return res.json();
}

async function init() {
  const s = await api("/api/session");
  csrf = s.csrf;
  const activityVisible = createActivity(api);
  const sel = document.getElementById("workspace");
  sel.innerHTML = "";
  for (const w of s.workspaces) {
    const o = document.createElement("option");
    o.value = w; o.textContent = w;
    sel.appendChild(o);
  }
  workspace = s.workspaces[0];
  sel.value = workspace;
  sel.onchange = () => {
    workspace = sel.value;
    lastSeq = 0;
    refresh();
    connectSse();
  };
  const links = document.getElementById("sections");
  const toggle = document.getElementById("section-toggle");
  const buttons = links.querySelectorAll("button");
  const tabs = document.querySelectorAll("main.tab");
  function setMenu(open) {
    links.toggleAttribute("data-open", open);
    toggle.setAttribute("aria-expanded", String(open));
  }
  toggle.onclick = () => setMenu(!links.hasAttribute("data-open"));
  links.addEventListener("keydown", (event) => {
    if (event.key === "Escape" && links.hasAttribute("data-open")) {
      setMenu(false);
      toggle.focus();
    }
  });
  for (const button of buttons) {
    button.onclick = () => {
      section = button.dataset.tab;
      for (const link of buttons) link.removeAttribute("aria-current");
      button.setAttribute("aria-current", "page");
      for (const tab of tabs) tab.hidden = tab.id !== section;
      document.getElementById("current-section").textContent = button.textContent;
      const onActivity = section === "activity";
      document.getElementById("legacy-controls").hidden = onActivity;
      if (links.hasAttribute("data-open")) toggle.focus();
      setMenu(false);
      activityVisible(onActivity);
      connectSse();
      refresh();
    };
  }
  activityVisible(true);
}

function connectSse() {
  clearTimeout(reconnect);
  stream?.close();
  stream = undefined;
  if (section === "activity" || !workspace) return;
  const es = new EventSource(`/api/events?workspace=${encodeURIComponent(workspace)}&since=${lastSeq}`);
  stream = es;
  es.onmessage = (e) => {
    if (stream !== es) return;
    try { const d = JSON.parse(e.data); if (d.seq) lastSeq = d.seq; } catch (err) { console.warn("sse parse", err); }
    refresh();
  };
  es.onerror = () => {
    if (stream !== es) return;
    es.close();
    reconnect = setTimeout(connectSse, 3000);
  };
}

async function refresh() {
  if (section === "activity" || !workspace) return;
  const current = workspace;
  const encoded = encodeURIComponent(current);
  try {
    const [b, a, p] = await Promise.all([
      api(`/api/board?workspace=${encoded}`),
      api(`/api/approvals?workspace=${encoded}`),
      api(`/api/policy?workspace=${encoded}`),
    ]);
    if (current !== workspace || section === "activity") return;
    renderBoard(b);
    renderApprovals(a.approvals || []);
    renderPolicy(p);
    document.getElementById("status").textContent = `${b.agents.length} agents, ${b.tasks.length} tasks`;
  } catch (e) {
    document.getElementById("status").textContent = "error: " + e.message;
  }
}

function renderBoard(b) {
  const el = document.getElementById("board");
  let html = "<h2>Agents</h2>";
  for (const a of b.agents) html += `<div class="card"><b>${escape(a.agent_id)}</b> <span class="pill">${escape(a.status)}</span> ${escape(a.app)} role=${escape(a.role || "-")}<div class="muted">last seen ${new Date(a.last_seen*1000).toISOString()}</div></div>`;
  if (!b.agents.length) html += "<div class='muted'>none</div>";
  html += "<h2>Tasks</h2>";
  for (const t of b.tasks) html += `<div class="card"><b>${escape(t.task_id)}</b> <span class="pill">${escape(t.status)}</span> ${escape(t.title)}<div class="muted">owner=${escape(t.owner || "-")} priority=${escape(String(t.priority))}</div><pre>${escape(t.body || "")}</pre></div>`;
  if (!b.tasks.length) html += "<div class='muted'>none</div>";
  html += "<h2>Locks</h2>";
  for (const l of b.locks) html += `<div class="card">${escape(l.resource)} -&gt; ${escape(l.owner)} (token ${escape(String(l.fencing_token))})</div>`;
  if (!b.locks.length) html += "<div class='muted'>none</div>";
  setHtml(el, html);
}

function renderApprovals(list) {
  const el = document.getElementById("approvals");
  let html = "<h2>Pending approvals</h2>";
  const pending = list.filter(x => x.status === "pending");
  for (const [index, a] of pending.entries()) {
    html += `<div class="card"><h3>${escape(a.action)}</h3><div class="muted">risk=${escape(a.risk)} by=${escape(a.requested_by)}</div><pre>${escape(a.details || "")}</pre><div class="row"><button class="btn ok" type="button" data-request="${index}" data-decision="approved">Approve</button><button class="btn danger" type="button" data-request="${index}" data-decision="denied">Deny</button></div></div>`;
  }
  if (!pending.length) html += "<div class='muted'>none pending</div>";
  html += "<h2>History</h2>";
  for (const a of list.filter(x => x.status !== "pending")) {
    html += `<div class="card">${escape(a.approval_id)}: ${escape(a.action)} -&gt; <b>${escape(a.status)}</b> <span class="muted">${escape(a.decided_by || "")}</span></div>`;
  }
  setHtml(el, html);
  for (const button of el.querySelectorAll("button[data-request]")) {
    const approval = pending[Number(button.dataset.request)];
    button.onclick = () => decide(approval.approval_id, approval.nonce, button.dataset.decision).catch(showLegacyError);
  }
}

async function decide(id, nonce, decision) {
  await api("/api/approvals/decide", { method: "POST", body: JSON.stringify({ approval_id: id, nonce, decision, decided_by: "human" }) });
  refresh();
}

function renderPolicy(p) {
  const el = document.getElementById("policy");
  setHtml(el, `<h2>Policy</h2><pre>${escape(JSON.stringify(p, null, 2))}</pre>` +
    `<div class="row"><button class="btn" type="button">Activate draft (if any)</button></div>`);
  el.querySelector("button").onclick = () => applyPolicy().catch(showLegacyError);
}

async function applyPolicy() {
  const p = await api(`/api/policy?workspace=${encodeURIComponent(workspace)}`);
  if (!p._hash) { alert("no draft"); return; }
  await api("/api/policy/apply", { method: "POST", body: JSON.stringify({ workspace, hash: p._hash, decided_by: "human" }) });
  refresh();
}

function escape(s) { return String(s).replace(/&/g,"&amp;").replace(/</g,"&lt;").replace(/>/g,"&gt;"); }

function setHtml(el, html) {
  const range = document.createRange();
  range.selectNodeContents(el);
  el.replaceChildren(range.createContextualFragment(html));
}

function showLegacyError(error) {
  document.getElementById("status").textContent = error.message;
}

init().catch((error) => {
  document.getElementById("activity-feedback").textContent = "Не удалось подключиться к Coord.";
  console.warn("[coord] Panel initialization failed", error);
});
