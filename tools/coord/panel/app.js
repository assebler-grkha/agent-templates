let csrf = null;
let workspace = null;
let lastSeq = 0;

async function api(path, opts = {}) {
  const res = await fetch(path, {
    ...opts,
    headers: { "Content-Type": "application/json", "X-Coord-CSRF": csrf || "", ...(opts.headers || {}) },
    credentials: "same-origin",
  });
  if (!res.ok) throw new Error(await res.text());
  return res.json();
}

async function init() {
  const s = await api("/api/session");
  csrf = s.csrf;
  const sel = document.getElementById("workspace");
  sel.innerHTML = "";
  for (const w of s.workspaces) {
    const o = document.createElement("option");
    o.value = w; o.textContent = w;
    sel.appendChild(o);
  }
  workspace = s.workspaces[0];
  sel.value = workspace;
  sel.onchange = () => { workspace = sel.value; refresh(); };
  document.querySelectorAll("nav button").forEach(b => {
    b.onclick = () => {
      document.querySelectorAll("nav button").forEach(x => x.classList.remove("active"));
      b.classList.add("active");
      document.querySelectorAll("main.tab").forEach(t => t.classList.remove("active"));
      document.getElementById(b.dataset.tab).classList.add("active");
    };
  });
  refresh();
  connectSse();
}

function connectSse() {
  const es = new EventSource(`/api/events?workspace=${encodeURIComponent(workspace)}&since=${lastSeq}`);
  es.onmessage = (e) => {
    try { const d = JSON.parse(e.data); if (d.seq) lastSeq = d.seq; } catch (err) { console.warn("sse parse", err); }    refresh();
  };
  es.onerror = (e) => { console.warn("sse error", e); setTimeout(connectSse, 3000); es.close(); };
}

async function refresh() {
  if (!workspace) return;
  try {
    const b = await api(`/api/board?workspace=${encodeURIComponent(workspace)}`);
    renderBoard(b);
    const a = await api(`/api/approvals?workspace=${encodeURIComponent(workspace)}`);
    renderApprovals(a.approvals || []);
    const p = await api(`/api/policy?workspace=${encodeURIComponent(workspace)}`);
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
  for (const a of pending) {
    html += `<div class="card"><h3>${escape(a.action)}</h3><div class="muted">risk=${escape(a.risk)} by=${escape(a.requested_by)}</div><pre>${escape(a.details || "")}</pre><div class="row"><button class="btn ok" onclick="decide('${escape(a.approval_id)}','${escape(a.nonce)}','approved')">Approve</button><button class="btn danger" onclick="decide('${escape(a.approval_id)}','${escape(a.nonce)}','denied')">Deny</button></div></div>`;
  }
  if (!pending.length) html += "<div class='muted'>none pending</div>";
  html += "<h2>History</h2>";
  for (const a of list.filter(x => x.status !== "pending")) {
    html += `<div class="card">${escape(a.approval_id)}: ${escape(a.action)} -&gt; <b>${escape(a.status)}</b> <span class="muted">${escape(a.decided_by || "")}</span></div>`;
  }
  setHtml(el, html);
}

async function decide(id, nonce, decision) {
  await api("/api/approvals/decide", { method: "POST", body: JSON.stringify({ approval_id: id, nonce, decision, decided_by: "human" }) });
  refresh();
}

function renderPolicy(p) {
  const el = document.getElementById("policy");
  setHtml(el, `<h2>Policy</h2><pre>${escape(JSON.stringify(p, null, 2))}</pre>` +
    `<div class="row"><button class="btn" onclick="applyPolicy()">Activate draft (if any)</button></div>`);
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

init().catch(e => { document.body.insertAdjacentHTML("afterbegin", `<pre style="color:#ff5c5c">${e.message}</pre>`); });
