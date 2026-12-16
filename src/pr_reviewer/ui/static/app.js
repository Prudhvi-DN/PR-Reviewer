"use strict";

// ── helpers ──────────────────────────────────────────────────────────────────
const $ = (s, el = document) => el.querySelector(s);
const $$ = (s, el = document) => [...el.querySelectorAll(s)];
const esc = (v) => String(v ?? "").replace(/[&<>"']/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]));
const fmtN = (n) => (n ?? 0).toLocaleString();
// Reviews saved before the wording fix still say "1 issue(s)": show them with the right plural.
const fixPlural = (t) => String(t ?? "").replace(/\b(\d+) ([A-Za-z ]+?)\(s\)/g, (_, n, w) => `${n} ${w}${n === "1" ? "" : "s"}`);
const pl = (n, one, many = one + "s") => `${fmtN(n)} ${n === 1 ? one : many}`;
const ago = (t) => { const s = Math.round(Date.now() / 1000 - t); return s < 60 ? `${s}s ago` : s < 3600 ? `${Math.round(s / 60)}m ago` : s < 86400 ? `${Math.round(s / 3600)}h ago` : `${Math.round(s / 86400)}d ago`; };
const LAYER = { webapp: "Angular app", webapi: "Web API", database: "Database", devdb: "Dev database" };
const SEV = { critical: "Critical", high: "High", medium: "Medium", low: "Low", info: "Info" };
const VERDICT_SHADE = { "Changes required": "critical", "Review recommended": "medium", "Awaiting companion changes": "medium", "No blocking issues found": "low" };
const LEVEL_COLOR = { critical: "--sev-critical", high: "--sev-high", medium: "--sev-medium", low: "--ok" };

const state = { mode: "pr", status: null, current: null, pollTimer: null, cy: null, xcy: null, exploreData: null, exploreFocus: "", tab: "review", renderedId: null, view: "new-view", sevFilter: {} };

async function api(path, opts = {}) {
  const res = await fetch(path, { headers: { "Content-Type": "application/json" }, ...opts });
  const data = await res.json().catch(() => ({}));
  if (!res.ok) throw new Error(data.error || res.statusText);
  return data;
}

function toast(msg, isErr = false) {
  const el = document.createElement("div");
  el.className = "toast" + (isErr ? " err" : "");
  el.textContent = msg;
  $("#toasts").append(el);
  setTimeout(() => el.remove(), 4200);
}

function confirmDialog(title, text, okLabel = "Confirm") {
  const dlg = $("#confirm");
  $("#confirm-title").textContent = title;
  $("#confirm-text").textContent = text;
  $("#confirm-ok").textContent = okLabel;
  return new Promise((resolve) => {
    dlg.addEventListener("close", () => resolve(dlg.returnValue === "ok"), { once: true });
    dlg.showModal();
  });
}

// ── shell: nav, theme, breadcrumbs ───────────────────────────────────────────
function setCrumbs(parts) {
  $("#crumbs").innerHTML = parts.map((p, i) => i === parts.length - 1
    ? `<span class="cur" title="${esc(p)}">${esc(p)}</span>` : `<span>${esc(p)}</span><span class="sep">/</span>`).join("");
}

function showView(id) {
  state.view = id;
  $$(".view").forEach((v) => v.classList.toggle("hidden", v.id !== id));
  $$(".nav-item").forEach((n) => n.classList.toggle("active", n.dataset.view === id));
  if (id === "new-view") setCrumbs(["Reviews", "New review"]);
  if (id === "explore-view") setCrumbs(["Dependency map", "Code graph"]);
  document.dispatchEvent(new CustomEvent("prr:view", { detail: id }));   // depmap.js sets up the Dependencies views
  if (id !== "review-view" && location.search) history.replaceState(null, "", location.pathname);
  closeRail();
  window.scrollTo({ top: 0 });
}

function closeRail() { $("#rail").classList.remove("open"); $("#scrim").classList.add("hidden"); }

// The sidebar can be closed: on a wide screen it collapses and the page takes the full width (remembered between visits);
// on a phone it is an overlay, as before.
const railIsOverlay = () => matchMedia("(max-width: 860px)").matches;
function setRailClosed(closed, focus = true) {
  document.documentElement.classList.toggle("rail-collapsed", closed);
  try { localStorage.setItem("prr-rail", closed ? "closed" : "open"); } catch {}
  $("#menu-btn").setAttribute("aria-expanded", String(!closed));
  if (focus) (closed ? $("#menu-btn") : $("#rail-close")).focus();
}
function toggleRail() {
  if (railIsOverlay()) { const open = $("#rail").classList.toggle("open"); $("#scrim").classList.toggle("hidden", !open); return; }
  setRailClosed(!document.documentElement.classList.contains("rail-collapsed"));
}

function toggleTheme() {
  const root = document.documentElement;
  const dark = root.dataset.theme ? root.dataset.theme === "dark" : matchMedia("(prefers-color-scheme: dark)").matches;
  root.dataset.theme = dark ? "light" : "dark";
  try { localStorage.setItem("prr-theme", root.dataset.theme); } catch {}
  if (state.tab === "graph" && state.current?.result) renderGraph(state.current.result);
  // graphs read their colours when they are drawn, so the open ones are drawn again in the new theme
  document.dispatchEvent(new CustomEvent("prr:theme"));
  if (!$("#explore-view").classList.contains("hidden") && state.exploreData) renderExploreGraph(state.exploreData.graph);
}

// ── status (baselines + connections) ─────────────────────────────────────────
const chip = (on, text, title = "") => `<span class="chip ${on ? "on" : "off"}" title="${esc(title)}"><span class="dot"></span>${esc(text)}</span>`;

async function loadStatus() {
  const s = await api("/api/status");
  state.status = s;
  $("#baseline").innerHTML = ["webapp", "webapi", "database"].map((r) => {
    const b = s.repos[r] || {};
    if (!b.path) return chip(false, `${LAYER[r]}: not configured`);
    const commit = (b.commit || "").slice(0, 8);
    return chip(!!commit, `${LAYER[r]} ${commit ? "· " + commit : "· not indexed"}`, `${b.path}\nIndexed ${b.indexed_at || "never"}, ${fmtN(b.files)} files`);
  }).join("");
  $("#config").innerHTML = [
    chip(s.llm.configured, s.llm.configured ? `AI: ${s.llm.model}` : "AI review not configured"),
    chip(s.tokens.azure, s.tokens.azure ? "Azure DevOps" : "Azure DevOps token missing"),
  ].join("");
}

// ── form ─────────────────────────────────────────────────────────────────────
function setMode(mode) {
  state.mode = mode;
  $$(".seg-btn[data-mode]").forEach((b) => { b.classList.toggle("active", b.dataset.mode === mode); b.setAttribute("aria-selected", b.dataset.mode === mode); });
  $(".mode-local").classList.toggle("hidden", mode !== "local");
  $(".mode-pr").classList.toggle("hidden", mode !== "pr");
}

async function loadBranches() {
  try {
    const rows = await api(`/api/branches?repo=${encodeURIComponent($("#repo-select").value)}`);
    $("#branch-list").innerHTML = rows.map((r) => `<option value="${esc(r.name)}">${esc(r.when)}: ${esc(r.subject)}</option>`).join("");
  } catch { $("#branch-list").innerHTML = ""; }
}

async function submitReview(ev) {
  ev.preventDefault();
  const f = ev.target;
  const body = { mode: state.mode, offline: f.offline.checked, auto_related: f.auto_related.checked,
    related: (f.related.value || "").split(/\s+/).filter(Boolean) };
  if (state.mode === "pr") body.pr_url = f.pr_url.value.trim();
  else { body.repo = f.repo.value; body.head = f.head.value.trim(); }
  $("#form-error").classList.add("hidden");
  $("#run-btn").disabled = true;
  try {
    const job = await api("/api/reviews", { method: "POST", body: JSON.stringify(body) });
    await loadHistory();
    openReview(job.id);
  } catch (e) {
    $("#form-error").textContent = e.message;
    $("#form-error").classList.remove("hidden");
  } finally { $("#run-btn").disabled = false; }
}

// Split a review title ("Datanitiv.OneView.Database.App #14102: Release 1.34") into repo, PR number and subject.
function historyParts(j) {
  const t = j.title || "";
  let m, repo = "", pr = "", title = t;
  if ((m = t.match(/^(.*?) #(\d+): (.*)$/))) [repo, pr, title] = [m[1], "#" + m[2], m[3]];
  else if ((m = t.match(/^(.*?)\/pullrequest\/(\d+)$/))) [repo, pr, title] = [m[1], "#" + m[2], ""];
  else if ((m = t.match(/^([^:]+): (.*)$/))) [repo, title] = [m[1], m[2]];
  else repo = LAYER[j.repo] || j.repo || "";
  repo = repo.replace(/^Datanitiv\.OneView\./, "");
  const role = /database/i.test(repo) ? "database" : /webapi|api/i.test(repo) ? "webapi" : "webapp";
  return { repo, pr, title, role };
}

// ── history ──────────────────────────────────────────────────────────────────
async function loadHistory() {
  const rows = await api("/api/reviews");
  $("#history-count").textContent = rows.length || "";
  $("#history").innerHTML = rows.length ? rows.map((j) => {
    const p = historyParts(j);
    const badge = j.status === "done" ? `<span class="risk-num lvl-${esc(j.risk?.level)}">${j.risk?.score ?? ""}</span>`
      : j.status === "failed" ? `<span class="risk-num lvl-critical">Failed</span>`
      : j.status === "running" || j.status === "queued" ? `<span class="status-run">Running</span>` : "";
    const note = j.status === "skipped" ? "Skipped" : j.status === "failed" ? "Not completed" : "";
    const active = state.current?.id === j.id && state.view === "review-view" ? " active" : "";
    const where = [p.repo, p.pr].filter(Boolean).join(" ");
    return `<li data-id="${esc(j.id)}" class="hi${active}" title="${esc(j.title)}">
      <div class="hi-top"><span class="hi-title">${esc(p.title || where)}</span>${badge}</div>
      <div class="hi-meta">${esc([p.title ? where : "", note, ago(j.created)].filter(Boolean).join(" · "))}</div></li>`;
  }).join("") : `<li class="empty-row">No reviews yet</li>`;
  $$("#history li[data-id]").forEach((li) => li.addEventListener("click", () => openReview(li.dataset.id)));
  renderRecent(rows);
}

// Recent reviews as a risk chart on the start page: one bar per review, in its risk colour.
function renderRecent(rows) {
  const list = rows.slice(0, 6);
  $("#recent").classList.toggle("hidden", !list.length);
  $("#recent-chart").innerHTML = list.map((j) => {
    const p = historyParts(j), done = j.status === "done", score = j.risk?.score ?? 0, lvl = j.risk?.level || "low";
    const state = done ? "" : j.status === "failed" ? "Failed" : j.status === "skipped" ? "Skipped" : "Running";
    return `<li><button type="button" data-id="${esc(j.id)}" title="${esc(j.title)}">
      <span class="rc-title"><b>${esc(p.title || p.repo)}</b><small>${esc([p.repo, p.pr, ago(j.created)].filter(Boolean).join(" · "))}</small></span>
      <span class="rc-bar">${done ? `<i class="bar-${esc(lvl)}" style="width:${Math.max(3, Math.min(100, score))}%"></i>` : `<em>${state}</em>`}</span>
      <span class="rc-num lvl-${esc(lvl)}">${done ? score : ""}</span></button></li>`;
  }).join("");
  $$("#recent-chart button").forEach((b) => b.addEventListener("click", () => openReview(b.dataset.id)));
}

// ── review view ──────────────────────────────────────────────────────────────
async function openReview(id) {
  clearTimeout(state.pollTimer);
  state.renderedId = null;
  state.sevFilter = {};
  state.pipeAuto = null;
  $("#pipeline-panel").open = true;
  showView("review-view");
  $$(".nav-item").forEach((n) => n.classList.remove("active"));
  history.replaceState(null, "", `?review=${encodeURIComponent(id)}`);
  await poll(id);
}

async function poll(id) {
  let job;
  try { job = await api(`/api/reviews/${encodeURIComponent(id)}`); } catch { return; }
  state.current = job;
  setCrumbs(["Reviews", job.title]);
  renderHeader(job);
  renderPipeline(job);
  $("#r-error").classList.toggle("hidden", !job.error);
  $("#r-error").classList.toggle("info", job.status === "skipped");
  $("#r-error").textContent = job.error || "";
  $("#log-out").textContent = (job.logs || []).map((l) => `${new Date(l.t * 1000).toLocaleTimeString()}  ${l.msg}`).join("\n") || "No activity recorded yet.";
  if (job.result && state.renderedId !== job.id) { state.renderedId = job.id; renderResult(job); }
  else if (!job.result) $('[data-pane="review"]').innerHTML = job.status === "failed" || job.status === "skipped" ? "" : `<div class="panel"><div class="panel-body muted">Review in progress…</div></div>`;
  if (job.status === "queued" || job.status === "running") state.pollTimer = setTimeout(() => poll(id), 700);
  else { loadHistory(); loadStatus(); }
  $$("#history li").forEach((li) => li.classList.toggle("active", li.dataset.id === id));
}

// ── charts (inline SVG / CSS, themed from the palette) ───────────────────────
const ZONES = [["low", "Low", 0], ["medium", "Medium", 25], ["high", "High", 50], ["critical", "Critical", 75]];
const LAYER_REPO = { "Angular app": "webapp", "Web API": "webapi", "Database": "database", "Dev database": "devdb" };
const SEV_ORDER = ["critical", "high", "medium", "low", "info"];

// Semicircle risk gauge: four zones (the same 25/50/75 cut-offs the scorer uses), filled up to the score.
function riskGauge(score, level) {
  const cx = 110, cy = 104, r = 88, gap = 3.2;
  const pt = (a) => [cx + r * Math.cos((a * Math.PI) / 180), cy - r * Math.sin((a * Math.PI) / 180)];
  const arc = (s0, s1) => {
    const [x0, y0] = pt(180 - s0 * 1.8 - gap), [x1, y1] = pt(180 - s1 * 1.8 + gap);
    return `M${x0.toFixed(2)} ${y0.toFixed(2)}A${r} ${r} 0 0 1 ${x1.toFixed(2)} ${y1.toFixed(2)}`;
  };
  const s = Math.max(0, Math.min(100, score));
  const zones = ZONES.map(([k, , from]) => {
    const f = Math.max(0, Math.min(1, (s - from) / 25));
    const col = `var(--${k === "low" ? "ok-dot" : "viz-" + k})`;
    return `<path d="${arc(from, from + 25)}" class="g-track" stroke="${col}" pathLength="1"/>`
      + (f > 0 ? `<path d="${arc(from, from + 25)}" class="g-fill" stroke="${col}" pathLength="1" style="--f:${f.toFixed(3)};--d:${from * 9}ms"/>` : "");
  }).join("");
  const [mx, my] = pt(180 - s * 1.8);
  return `<div class="gauge" role="img" aria-label="Risk score ${score} of 100, ${esc(level)} risk">
    <svg viewBox="0 0 220 124" aria-hidden="true">${zones}
      <circle class="g-knob" cx="${mx.toFixed(2)}" cy="${my.toFixed(2)}" r="6.5"/></svg>
    <div class="g-read"><span class="g-num">${score}</span><span class="g-lvl lvl-${esc(level)}">${esc(level[0].toUpperCase() + level.slice(1))} risk</span></div>
    <div class="g-scale" aria-hidden="true"><span>0</span><span>25</span><span>50</span><span>75</span><span>100</span></div>
  </div>`;
}

// One stacked strip plus a bar per severity.
function severityChart(items) {
  const counts = SEV_ORDER.map((k) => [k, items.filter((i) => i.severity === k).length]).filter(([, n]) => n);
  const total = items.length;
  if (!total) return `<div class="chart-empty"><span class="ok-mark" aria-hidden="true">✓</span><b>Nothing flagged</b><span class="muted small">No issues or regression risks were found.</span></div>`;
  const max = Math.max(...counts.map(([, n]) => n));
  return `<div class="sevchart">
    <div class="strip" role="img" aria-label="${counts.map(([k, n]) => `${n} ${k}`).join(", ")}">${counts.map(([k, n]) => `<i class="s-${k}" style="flex:${n}" title="${n} ${SEV[k]}"></i>`).join("")}</div>
    <ul class="rows">${counts.map(([k, n]) => `<li><span class="rl"><i class="dot s-${k}"></i>${SEV[k]}</span>
      <span class="rt"><i class="s-${k}" style="width:${(n / max) * 100}%"></i></span><b class="rv">${n}</b></li>`).join("")}</ul></div>`;
}

// Files affected per layer, in the layer's own colour.
function impactChart(impact) {
  if (!impact.length) return `<div class="chart-empty"><span class="ok-mark" aria-hidden="true">✓</span><b>Contained</b><span class="muted small">Nothing outside the change depends on it.</span></div>`;
  const max = Math.max(1, ...impact.map((x) => x.files));
  const rows = [...impact].sort((a, b) => b.files - a.files);
  return `<ul class="rows impact">${rows.map((x) => `<li><span class="rl"><i class="dot repo-c-${LAYER_REPO[x.layer] || "webapi"}"></i>${esc(x.layer)}</span>
      <span class="rt"><i class="repo-c-${LAYER_REPO[x.layer] || "webapi"}" style="width:${(x.files / max) * 100}%"></i></span><b class="rv">${fmtN(x.files)}</b>
      ${x.examples?.[0] ? `<span class="rx" title="${esc(x.examples.join(", "))}">${esc(x.examples[0])}</span>` : ""}</li>`).join("")}</ul>`;
}

// How the score is made up: a composition strip, then a bar per factor.
function factorChart(factors, score) {
  if (!factors.length) return `<p class="muted pad">No risk factors.</p>`;
  const rows = [...factors].sort((a, b) => b.points - a.points);
  const total = rows.reduce((a, f) => a + f.points, 0) || 1, max = Math.max(1, rows[0].points);
  const tone = (i) => `color-mix(in srgb, var(--brand) ${Math.max(0, 100 - i * (100 / Math.max(rows.length, 2)))}%, var(--brand-2))`;
  return `<div class="factorchart">
    <div class="strip" role="img" aria-label="Score composition">${rows.map((f, i) => `<i style="flex:${f.points};background:${tone(i)}" title="${esc(f.name)}: ${f.points}"></i>`).join("")}</div>
    <ul class="rows factors2">${rows.map((f, i) => `<li><span class="rl"><i class="dot" style="background:${tone(i)}"></i>${esc(f.name)}</span>
      <span class="rt"><i style="width:${(f.points / max) * 100}%;background:${tone(i)}"></i></span><b class="rv">+${f.points}</b>
      <span class="rx">${esc(f.detail)}</span></li>`).join("")}</ul>
    <div class="factor-total"><span>Total risk score</span><b>${score}<small> / 100</small></b></div></div>`;
}

function renderHeader(job) {
  const r = job.result, pr = r?.pr || {}, doc = r?.document;
  $("#r-title").textContent = job.title;
  const parts = job.mode === "pr" ? [] : ["Local branch"];
  if (pr.repo) parts.push(LAYER[pr.repo] || pr.repo);
  if (pr.source_branch) parts.push(`${pr.source_branch} → ${(pr.target_branch || "develop").replace(/^origin\//, "")}`);
  if (pr.files) parts.push(`${pl(pr.files, "file")}, ${pl(pr.lines_changed, "line")}`);
  $("#r-sub").innerHTML = parts.map(esc).join('<span class="sep"></span>')
    + (pr.url ? `<span class="sep"></span><a href="${esc(pr.url)}" target="_blank" rel="noopener">Open pull request ↗</a>` : "");
  // Once there is a verdict it leads the banner below; the header only carries the states that have none yet.
  $("#r-verdict").innerHTML = doc ? ""
    : job.status === "failed" ? `<span class="sev sev-lg sev-critical">Failed</span>`
    : job.status === "skipped" ? `<span class="sev sev-lg sev-info">Skipped</span>` : `<span class="status-run">In progress</span>`;
}

const STATUS_TEXT = { pending: "Pending", running: "Running", done: "Done", failed: "Failed", skipped: "Skipped" };

function stepDetail(st) {
  const d = st.detail || {};
  if (st.status === "pending" || st.status === "running") return "";
  if (st.status === "failed") return esc(d.error || (d.errors || []).join("; ") || "Failed");
  if (st.status === "skipped") return esc(d.reason || "Skipped");
  switch (st.key) {
    case "fetch": return Object.entries(d).map(([r, v]) => `${LAYER[r] || r} ${esc(v.commit)}${v.new_commits ? ` (+${v.new_commits})` : ""}`).join("<br>");
    case "index": return Object.entries(d.repos || {}).map(([r, v]) => `${LAYER[r] || r}: ${fmtN(v.parsed)} of ${fmtN(v.files)} re-parsed`).join("<br>");
    case "changes": return d.files != null ? `${pl(d.files, "file")}, ${pl(d.lines, "line")}` : "";
    case "related": return d.found != null ? (d.found ? (d.prs || []).map(esc).join("<br>") : "None found")
      + (d.notes?.length ? `<br><span title="${esc(d.notes.join(" "))}">${esc(d.notes[0]).slice(0, 70)}…</span>` : "") : "";
    case "graph": return d.nodes != null ? `${fmtN(d.nodes)} nodes, ${fmtN(d.files)} files` : "";
    case "overlay": return d.files != null ? `${pl(d.files, "changed file")} applied` : "";
    case "diff": return d.added != null ? `${d.modified} modified, ${d.removed} removed, ${d.added} added` : "";
    case "impact": return d.nodes != null ? `${pl(d.files, "file")} outside the change${d.repos?.length ? "<br>" + d.repos.map((r) => LAYER[r] || r).join(", ") : ""}` : "";
    case "rules": return d.findings != null ? pl(d.findings, "finding") : "";
    case "llm": return d.prompt_chars != null ? `${d.called ? "Sent" : "Prepared"} ${fmtN(d.est_prompt_tokens)} tokens${d.prompt_tokens ? `<br>${fmtN(d.prompt_tokens)} in, ${fmtN(d.completion_tokens)} out` : ""}${d.error ? "<br>" + esc(d.error).slice(0, 90) : ""}` : "";
    case "risk": return d.score != null ? `${d.score}/100, ${esc(d.level)}` : "";
  }
  return "";
}

function renderPipeline(job) {
  const done = job.steps.filter((s) => s.status === "done" || s.status === "skipped").length;
  const total = job.steps.reduce((a, s) => a + (s.ms || 0), 0);
  $("#pipeline-summary").textContent = `${done} of ${job.steps.length} steps${total ? " · " + (total / 1000).toFixed(1) + " s" : ""}`;
  $("#seg-bar").innerHTML = job.steps.map((s) => `<i class="${s.status}"></i>`).join("");
  if (job.status === "done" && state.pipeAuto !== job.id) { state.pipeAuto = job.id; $("#pipeline-panel").open = false; }
  const timed = job.steps.filter((s) => s.ms > 0);
  const slow = timed.reduce((a, s) => (!a || s.ms > a.ms ? s : a), null);
  $("#time-strip").classList.toggle("hidden", !timed.length);
  $("#time-strip").innerHTML = timed.length ? `<div class="ts-head"><b>Where the time went</b><span class="muted small">${slow ? `${esc(slow.label)} took ${Math.round((slow.ms / total) * 100)}% of ${(total / 1000).toFixed(1)} s` : ""}</span></div>
    <div class="strip ts-bar" role="img" aria-label="Time spent per step">${timed.map((s) => `<i class="${s === slow ? "peak" : ""}" style="flex:${s.ms}" title="${esc(s.label)}: ${s.ms < 1000 ? s.ms + " ms" : (s.ms / 1000).toFixed(1) + " s"}"></i>`).join("")}</div>` : "";
  const mark = { done: "✓", failed: "!", skipped: "–" };
  $("#pipeline").style.setProperty("--steps", job.steps.length);
  $("#pipeline").innerHTML = job.steps.map((st, i) => `
    <li class="${st.status}" title="${esc(st.hint)}">
      <div class="n"><span class="bubble">${mark[st.status] || i + 1}</span></div>
      <div class="l">${esc(st.label)}</div>
      <div class="st">${STATUS_TEXT[st.status] || ""}${st.ms != null ? ` <span class="ms">· ${st.ms < 1000 ? st.ms + " ms" : (st.ms / 1000).toFixed(1) + " s"}</span>` : ""}</div>
      <div class="d">${stepDetail(st)}</div>
    </li>`).join("");
}

function renderResult(job) {
  const r = job.result;
  const gn = r.graph?.nodes || [], changed = gn.filter((n) => n.change).length, outside = (r.document?.impact || []).reduce((a, x) => a + x.files, 0);
  $("#t-graph").textContent = gn.length || "";
  const gnote = gn.length ? `${pl(gn.length, "item")} in the graph: ${changed} changed in this branch and ${gn.length - changed} that depend on them, spread over ${pl(outside, "file")} outside the change.` : "";
  $("#t-graph").title = gnote; $("#graph-note").textContent = gnote;
  renderReview(job);
  if (state.tab === "graph") renderGraph(r);
}

// ── review tab (the document) ────────────────────────────────────────────────
function locText(loc) {
  if (!loc?.file) return "";
  const text = `${loc.file}${loc.line ? ":" + loc.line : ""}`;
  return loc.url ? `<a class="loc" href="${esc(loc.url)}" target="_blank" rel="noopener">${esc(text)}</a>` : `<span class="loc">${esc(text)}</span>`;
}

function issueCard(it, open = false) {
  const affected = (it.affected || []).map((a) => {
    if (!a.layer) return `<li>${esc(a.name)}</li>`;
    const where = a.file && !a.file.startsWith("__") ? `${a.file}:${a.line}` : "";
    const whereHtml = where ? (a.url ? `<a class="loc" href="${esc(a.url)}" target="_blank" rel="noopener">${esc(where)}</a>` : `<span class="loc">${esc(where)}</span>`) : "";
    return `<li><span class="layer">${esc(a.layer)}</span><code>${esc(a.name)}</code>${whereHtml}${a.note ? `<span class="muted">${esc(a.note)}</span>` : ""}</li>`;
  }).join("");
  const block = (label, text) => text ? `<div class="label">${label}</div><p>${esc(text)}</p>` : "";
  return `
    <details class="issue ${esc(it.severity)}" data-sev="${esc(it.severity)}"${open ? " open" : ""}>
      <summary>
        <span class="num">${it.number}</span>
        <span class="title">${esc(it.title)}</span>
        <span class="sev sev-${esc(it.severity)}">${esc(SEV[it.severity] || it.severity)}</span>
        <span class="chev" aria-hidden="true">›</span>
        <span class="sub">${esc(it.category)} · ${esc(it.source)}${it.location?.file ? ` · ${esc(it.location.layer)} · ${locText(it.location)}` : ""}</span>
      </summary>
      <div class="issue-body">
        ${block("Problem", it.problem)}
        ${block("Impact", it.impact)}
        ${affected ? `<div class="label">Affected areas</div><ul class="affected">${affected}</ul>` : ""}
        ${block("Expected resolution", it.resolution)}
      </div>
    </details>`;
}

function filterBar(key, items) {
  const present = ["critical", "high", "medium", "low", "info"].filter((s) => items.some((i) => i.severity === s));
  if (present.length < 2) return "";
  const cur = state.sevFilter[key] || "all";
  return `<div class="filters" data-key="${key}">${["all", ...present].map((s) =>
    `<button class="filter${cur === s ? " active" : ""}" data-sev="${s}">${s === "all" ? "All" : SEV[s]}${s === "all" ? ` ${items.length}` : ` ${items.filter((i) => i.severity === s).length}`}</button>`).join("")}</div>`;
}

const ROLE = { webapi: "Web API", webapp: "Angular app", database: "Database" };

function relatedPanel(doc) {
  const rel = doc.related || [], deps = doc.dependencies || [];
  if (!rel.length && !deps.length) return "";
  return `<section class="doc-section"><header><h3>Reviewed together with <span class="count">${rel.length}</span></h3>
      <span class="muted small">Treated as already merged.</span></header>
    <div class="tbl-wrap"><table><thead><tr><th>Layer</th><th>Pull request</th><th>Found via</th><th class="num">Files</th></tr></thead><tbody>
    ${rel.map((r) => `<tr><td><span class="repo-tag repo-${esc(r.role)}">${esc(ROLE[r.role] || r.role)}</span></td>
      <td><a href="${esc(r.url)}" target="_blank" rel="noopener">#${r.number}</a> ${esc(r.title)}${r.draft ? ' <span class="tag">draft</span>' : ""}</td>
      <td>${esc(r.via)}</td><td class="num">${r.files}</td></tr>`).join("")}
    </tbody></table></div>
    ${deps.length ? `<div class="doc-body"><b>Merge order</b><ul class="obs">${deps.map((d) =>
      `<li>Merge <b>${esc(ROLE[d.role] || d.role)} #${d.number}</b> first: this PR uses ${d.provides.map((x) => `<code>${esc(x)}</code>`).join(", ")}${d.count > d.provides.length ? ` and ${d.count - d.provides.length} more` : ""}.</li>`).join("")}</ul></div>` : ""}
  </section>`;
}

function aiLine(l) {
  if (!l || !l.prompt_chars) return "AI review off.";
  if (!l.called) return `AI review not run: ${l.error || "not configured"}.`;
  const used = l.prompt_tokens ? `${fmtN(l.prompt_tokens)} prompt and ${fmtN(l.completion_tokens)} response tokens`
                               : `about ${fmtN(l.est_prompt_tokens)} prompt tokens`;
  return `AI review by ${l.model}: ${used}.`;
}

function issueSection(key, title, items) {
  return `<section class="doc-section list" data-section="${key}">
    <header><h3>${title} <span class="count">${items.length}</span></h3>${filterBar(key, items)}</header>
    <div class="doc-body">${items.length ? items.map((it, i) => issueCard(it, key === "issues" && i === 0)).join("") : `<p class="none">None.</p>`}</div>
  </section>`;
}

function renderReview(job) {
  const r = job.result;
  const doc = r.document;
  const pane = $('[data-pane="review"]');
  const factors = doc.risk.factors || [];
  const shade = VERDICT_SHADE[doc.verdict] || "info";
  const affectedFiles = doc.impact.reduce((a, x) => a + x.files, 0);
  const findings = [...doc.issues, ...doc.regressions, ...(doc.awaiting || [])];
  pane.innerHTML = `
    <div class="verdict-box v-${shade}">
      <div class="vb-main"><h2 class="vb-title">${esc(doc.verdict)}</h2><p class="reason">${esc(fixPlural(doc.verdict_reason))}</p></div>
      <div class="vb-score" role="img" aria-label="Risk score ${doc.risk.score} of 100, ${esc(doc.risk.level)} risk"><b class="lvl-${esc(doc.risk.level)}">${doc.risk.score}</b><span>/ 100<br>${esc(doc.risk.level[0].toUpperCase() + doc.risk.level.slice(1))} risk</span></div>
      <div class="actions">
        ${job.comments ? `<button class="btn ghost sm" id="view-comment-btn">View PR comment</button>` : ""}
        <button class="btn ghost sm" id="copy-btn">Copy as PR comment</button>
        ${job.can_post ? `<button class="btn primary sm" id="post-btn">Post to pull request</button>` : ""}
      </div>
    </div>
    ${job.posted ? `<p class="posted">Posted to the pull request: summary ${esc(job.posted.summary)}, ${pl(job.posted.inline, "inline comment")}.</p>` : ""}
    <div class="stats">
      <div class="stat"><div class="k">Files changed</div><div class="v">${fmtN(r.pr?.files ?? 0)}</div></div>
      <div class="stat${doc.issues.length ? " warn" : ""}"><div class="k">Issues to resolve</div><div class="v">${doc.issues.length}</div></div>
      <div class="stat"><div class="k">Regression risks to verify</div><div class="v">${doc.regressions.length}</div></div>
      <div class="stat"><div class="k">Files affected outside the change</div><div class="v">${fmtN(affectedFiles)}</div></div>
    </div>
    <div class="overview${findings.length < 3 ? " two" : ""}">
      <section class="chart-card gauge-card"><h3>Risk score</h3>${riskGauge(doc.risk.score, doc.risk.level)}</section>
      ${findings.length >= 3 ? `<section class="chart-card"><h3>Findings by severity <span class="count">${findings.length}</span></h3>${severityChart(findings)}</section>` : ""}
      <section class="chart-card"><h3>Files affected by layer</h3>${impactChart(doc.impact)}</section>
    </div>
    ${relatedPanel(doc)}
    <section class="prose"><h3>Summary</h3><p>${esc(doc.summary)}</p></section>
    ${issueSection("issues", "Issues to resolve", doc.issues)}
    ${issueSection("regressions", "Regression risks to verify", doc.regressions)}
    ${(doc.awaiting || []).length ? issueSection("awaiting", "Waiting on companion changes", doc.awaiting) : ""}
    ${doc.observations.length ? `<section class="doc-section"><header><h3>Other observations <span class="count">${doc.observations.length}</span></h3></header><div class="doc-body"><ul class="obs">${doc.observations.map((o) => `<li><b>${esc(o.title)}</b>${o.file ? ` <span class="loc">${esc(o.file)}</span>` : ""}. ${esc(o.problem)}</li>`).join("")}</ul></div></section>` : ""}
    ${doc.impact.length ? `<section class="doc-section"><header><h3>Change impact</h3></header><div class="tbl-wrap">
      <table class="tbl-impact"><thead><tr><th>Layer</th><th class="num">Files</th><th>Examples</th></tr></thead><tbody>
      ${doc.impact.map((x) => `<tr><td>${esc(x.layer)}</td><td class="num">${x.files}</td><td><div class="chips">${x.examples.map((e) => `<code>${esc(e)}</code>`).join("")}</div></td></tr>`).join("")}
      </tbody></table></div></section>` : ""}
    <div class="grid2">
      <section class="doc-section"><header><h3>Risk score breakdown</h3></header>
        <div class="doc-body">${factorChart(factors, doc.risk.score)}</div>
      </section>
      <section class="doc-section"><header><h3>Reviewed against</h3></header><div class="tbl-wrap">
        <table><tbody>${doc.baseline.map((b) => `<tr><td>${esc(b.layer)}</td><td><code>${esc(b.ref)} ${esc(b.commit)}</code></td><td class="muted">${esc(b.synced)}</td></tr>`).join("") || "<tr><td class='muted'>Not available</td></tr>"}</tbody></table></div>
        <div class="doc-body"><p class="muted small">${esc(aiLine(r.llm))}</p>
        ${doc.notes.length ? `<ul class="notes">${doc.notes.map((n) => `<li>${esc(n)}</li>`).join("")}</ul>` : ""}</div>
      </section>
    </div>`;

  $$(".filters", pane).forEach((bar) => bar.addEventListener("click", (ev) => {
    const b = ev.target.closest(".filter");
    if (!b) return;
    state.sevFilter[bar.dataset.key] = b.dataset.sev;
    $$(".filter", bar).forEach((x) => x.classList.toggle("active", x === b));
    $$(".issue", bar.closest(".doc-section")).forEach((c) => c.classList.toggle("hidden", b.dataset.sev !== "all" && c.dataset.sev !== b.dataset.sev));
  }));
  $("#view-comment-btn")?.addEventListener("click", () => openCommentView(job.comments));
  $("#copy-btn").addEventListener("click", async () => {
    try { await navigator.clipboard.writeText(r.markdown || ""); toast("Review copied as a PR comment"); }
    catch { toast("Copy failed. Your browser blocked clipboard access.", true); }
  });
  $("#post-btn")?.addEventListener("click", async () => {
    if (!(await confirmDialog("Post to pull request?", "The summary and inline comments will be visible to everyone on the pull request.", "Post review"))) return;
    $("#post-btn").disabled = true;
    try { await api(`/api/reviews/${job.id}/post`, { method: "POST" }); toast("Posted to the pull request"); state.renderedId = null; await poll(job.id); }
    catch (e) { toast(e.message, true); $("#post-btn").disabled = false; }
  });
}

// ── PR comment preview ───────────────────────────────────────────────────────
// A small markdown renderer for exactly what the reviewer writes: headings, bold, inline code, links, lists, quotes,
// tables, <details>/<summary> and <sub>. Everything is escaped first; only those few tags pass through, and links
// only to http(s), so AI-written text can't inject markup into this page.
const MD_TAG = /^<\/?(details|summary|sub|br)\s*\/?>$/i;

function mdText(s) {
  return s.split(/(`[^`]*`)/).map((part) => {
    if (/^`[^`]*`$/.test(part)) return `<code>${esc(part.slice(1, -1))}</code>`;
    return part.split(/(<\/?(?:details|summary|sub|br)\s*\/?>)/i).map((seg) =>
      MD_TAG.test(seg) ? seg.toLowerCase().replace(/\s+/g, "")
        : esc(seg.replace(/\\\|/g, "|")).replace(/\*\*([^*]+)\*\*/g, "<strong>$1</strong>")).join("");
  }).join("");
}

function mdInline(s) {
  const held = [];
  const hold = (html) => `\u0000${held.push(html) - 1}\u0000`;
  const linked = s.replace(/\[((?:[^\]`]|`[^`]*`)+)\]\((https?:\/\/[^\s)]+)\)/g,
    (_, text, url) => hold(`<a href="${esc(url)}" target="_blank" rel="noopener noreferrer">${mdText(text)}</a>`));
  return mdText(linked).replace(/\u0000(\d+)\u0000/g, (_, i) => held[+i]);
}

function mdList(lines) {
  let html = "";
  const stack = [];
  for (const raw of lines) {
    const m = raw.match(/^(\s*)([-*]|\d+\.)\s+(.*)$/);
    if (!m) { html = html.replace(/<\/li>$/, "") + `<br>${mdInline(raw.trim())}</li>`; continue; }
    const indent = m[1].length, tag = /\d/.test(m[2]) ? "ol" : "ul";
    if (!stack.length || indent > stack[stack.length - 1].indent) {
      if (stack.length) html = html.replace(/<\/li>$/, "");
      html += `<${tag}>`;
      stack.push({ indent, tag });
    } else {
      while (stack.length > 1 && indent < stack[stack.length - 1].indent) html += `</${stack.pop().tag}></li>`;
    }
    html += `<li>${mdInline(m[3])}</li>`;
  }
  while (stack.length) html += `</${stack.pop().tag}>` + (stack.length ? "</li>" : "");
  return html;
}

function mdCells(row) {
  return row.trim().replace(/^\|/, "").replace(/\|$/, "").split(/(?<!\\)\|/).map((c) => c.trim());
}

function mdBlocks(lines) {
  let html = "", i = 0, para = [];
  const flush = () => { if (para.length) { html += `<p>${para.map(mdInline).join("<br>")}</p>`; para = []; } };
  const isList = (l) => /^\s*([-*]|\d+\.)\s+/.test(l);
  while (i < lines.length) {
    const line = lines[i];
    let m;
    if (!line.trim()) { flush(); i++; continue; }
    if ((m = line.match(/^(#{1,4})\s+(.*)$/))) { flush(); html += `<h${m[1].length}>${mdInline(m[2])}</h${m[1].length}>`; i++; continue; }
    if (/^\s*<\/?(details|summary)\b/i.test(line)) { flush(); html += mdInline(line.trim()); i++; continue; }
    if (/^\s*<sub>/i.test(line)) { flush(); html += mdInline(line.trim()); i++; continue; }
    if (/^\s*>/.test(line)) {
      flush();
      const quote = [];
      while (i < lines.length && /^\s*>/.test(lines[i])) quote.push(lines[i++].replace(/^\s*>\s?/, ""));
      html += `<blockquote>${mdBlocks(quote)}</blockquote>`;
      continue;
    }
    if (/^\s*\|.*\|\s*$/.test(line) && /^\s*\|[\s:|-]+\|\s*$/.test(lines[i + 1] || "")) {
      flush();
      const head = mdCells(line), align = mdCells(lines[i + 1]).map((a) => /-:$/.test(a));
      i += 2;
      const rows = [];
      while (i < lines.length && /^\s*\|.*\|\s*$/.test(lines[i])) rows.push(mdCells(lines[i++]));
      const cell = (tag, c, k) => `<${tag}${align[k] ? ' class="num"' : ""}>${mdInline(c)}</${tag}>`;
      html += `<table><thead><tr>${head.map((c, k) => cell("th", c, k)).join("")}</tr></thead><tbody>`
        + rows.map((r) => `<tr>${r.map((c, k) => cell("td", c, k)).join("")}</tr>`).join("") + `</tbody></table>`;
      continue;
    }
    if (isList(line)) {
      flush();
      const items = [];
      while (i < lines.length && (isList(lines[i]) || (/^\s{2,}\S/.test(lines[i]) && items.length))) items.push(lines[i++]);
      html += mdList(items);
      continue;
    }
    if (/^\s*---+\s*$/.test(line)) { flush(); html += "<hr>"; i++; continue; }
    para.push(line);
    i++;
  }
  flush();
  return html;
}

function renderMarkdown(md) {
  return mdBlocks(String(md || "").replace(/\r/g, "").replace(/<!--[\s\S]*?-->/g, "").split("\n"));
}

const cv = { view: "summary", fmt: "rendered", comments: null };

function cvMarkdown() {
  const c = cv.comments;
  return cv.view === "summary" ? c.summary
    : c.inline.map((x) => `<!-- on ${x.file}:${x.line} -->\n${x.markdown}`).join("\n\n---\n\n");
}

function renderCommentView() {
  const c = cv.comments, body = $("#cv-body");
  const show = (md) => cv.fmt === "rendered" ? `<div class="md">${renderMarkdown(md)}</div>` : `<pre class="cv-source">${esc(md)}</pre>`;
  if (cv.view === "summary") body.innerHTML = show(c.summary);
  else if (!c.inline.length) {
    body.innerHTML = `<p class="cv-empty">No inline comments for this review. Only issues of ${esc(SEV[c.min_severity] || c.min_severity)} severity or above, on a line inside the change, get an inline comment; everything else is in the summary comment.</p>`;
  } else {
    body.innerHTML = c.inline.map((x) => `<div class="cv-inline">
      <div class="cv-anchor"><span class="sev sev-${esc(x.severity)}">${esc(SEV[x.severity] || x.severity)}</span> on <code>${esc(x.file)}:${x.line}</code></div>
      <div class="cv-card">${show(x.markdown)}</div></div>`).join("");
  }
  $$("#comment-view [data-cv]").forEach((b) => { const on = b.dataset.cv === cv.view; b.classList.toggle("active", on); b.setAttribute("aria-selected", on); });
  $$("#comment-view [data-fmt]").forEach((b) => { const on = b.dataset.fmt === cv.fmt; b.classList.toggle("active", on); b.setAttribute("aria-selected", on); });
  $("#cv-inline-n").textContent = c.inline.length;
  body.scrollTop = 0;
}

function openCommentView(comments) {
  if (!comments) return;
  Object.assign(cv, { view: "summary", fmt: "rendered", comments });
  renderCommentView();
  $("#comment-view").showModal();
}

{
  const dlg = $("#comment-view");
  dlg.addEventListener("click", (ev) => {
    if (ev.target === dlg) return dlg.close();            // click on the backdrop
    const tab = ev.target.closest("[data-cv]"), fmt = ev.target.closest("[data-fmt]");
    if (tab) { cv.view = tab.dataset.cv; renderCommentView(); }
    if (fmt) { cv.fmt = fmt.dataset.fmt; renderCommentView(); }
  });
  $("#cv-close").addEventListener("click", () => dlg.close());
  $("#cv-copy").addEventListener("click", async () => {
    try { await navigator.clipboard.writeText(cvMarkdown()); toast(cv.view === "summary" ? "Summary comment copied" : "Inline comments copied"); }
    catch { toast("Copy failed. Your browser blocked clipboard access.", true); }
  });
}

// ── impact graph tab ─────────────────────────────────────────────────────────
// Hover name: with many nodes the labels are hidden until you zoom in, so show the name of the dot under the pointer.
function attachHover(cy, host) {
  let tip = host.querySelector(".gtip");
  if (!tip) { tip = document.createElement("div"); tip.className = "gtip hidden"; host.appendChild(tip); }
  cy.on("mouseover", "node", (ev) => {
    const d = ev.target.data();
    tip.textContent = `${LAYER[d.repo] || d.repo}: ${d.full || d.label}`;
    tip.classList.remove("hidden");
    ev.target.closedNeighborhood().addClass("nb");
  });
  cy.on("mousemove", (ev) => {
    const r = host.getBoundingClientRect(), x = ev.originalEvent.clientX - r.left, y = ev.originalEvent.clientY - r.top;
    tip.style.left = `${Math.min(x + 14, r.width - tip.offsetWidth - 8)}px`;
    tip.style.top = `${Math.min(y + 14, r.height - tip.offsetHeight - 8)}px`;
  });
  cy.on("mouseout", "node", () => { tip.classList.add("hidden"); cy.elements().removeClass("nb"); });
}

// Shared graph look: layer-coloured nodes sized by how connected they are, a soft halo, pill labels,
// and edges that blend from the colour of the caller to the colour of what it calls.
const SHAPE = { webapp: "ellipse", webapi: "round-rectangle", database: "diamond", devdb: "diamond" };

function cyTheme() {
  const css = getComputedStyle(document.documentElement);
  return (name) => css.getPropertyValue(name).trim();
}

function cyElements(g, v, labelMax, extra = () => ({})) {
  const deg = {};
  g.edges.forEach((e) => { deg[e.source] = (deg[e.source] || 0) + 1; deg[e.target] = (deg[e.target] || 0) + 1; });
  const byId = Object.fromEntries(g.nodes.map((n) => [n.id, n]));
  const col = (n) => v(`--repo-${n?.repo}`) || v("--text-3");
  return [
    ...g.nodes.map((n) => ({ data: { ...n, color: col(n), shape: SHAPE[n.repo] || "ellipse", size: 15 + Math.min(13, (deg[n.id] || 0) * 1.6),
      label: n.label.length > labelMax ? n.label.slice(0, labelMax - 2) + "..." : n.label, ...extra(n) } })),
    ...g.edges.map((e) => ({ data: { id: `${e.source}>${e.target}${e.kind ? ">" + e.kind : ""}`, source: e.source, target: e.target, kind: e.kind,
      grad: `${col(byId[e.source])} ${col(byId[e.target])}`, tint: col(byId[e.target]) } })),
  ];
}

function cyStyle(g, v, startSel) {
  const dense = g.edges.length > 60, big = g.nodes.length > 60;
  return [
    { selector: "node", style: {
      "background-color": "data(color)", shape: "data(shape)", width: "data(size)", height: "data(size)",
      "border-width": 2.5, "border-color": v("--surface"),
      "underlay-color": "data(color)", "underlay-opacity": 0.18, "underlay-padding": 5, "underlay-shape": "ellipse",
      label: "data(label)", "font-family": v("--sans"), "font-size": 11, "font-weight": 500, color: v("--text"),
      "text-valign": "bottom", "text-margin-y": 7, "text-wrap": "ellipsis", "text-max-width": 128,
      "text-background-color": v("--surface"), "text-background-opacity": 0.86, "text-background-padding": 2.5, "text-background-shape": "roundrectangle",
      "min-zoomed-font-size": 0, "transition-property": "opacity, underlay-opacity, width, height", "transition-duration": "160ms" } },
    { selector: 'node[repo = "devdb"]', style: { "border-style": "dashed", "border-color": v("--repo-devdb") } },
    { selector: startSel, style: { width: 30, height: 30, "border-width": 4, "border-color": v("--text"), "underlay-color": v("--brand"), "underlay-opacity": 0.4, "underlay-padding": 9, "font-weight": 700, "font-size": 11, "min-zoomed-font-size": 0 } },
    { selector: 'node[severity = "critical"], node[severity = "high"]', style: { "underlay-color": v("--sev-critical"), "underlay-opacity": 0.38, "underlay-padding": 9 } },
    { selector: "edge", style: {
      width: dense ? 1 : 1.6, opacity: dense ? 0.4 : 0.62, "curve-style": dense ? "straight" : "bezier",
      "line-fill": "linear-gradient", "line-gradient-stop-colors": "data(grad)", "line-color": "data(tint)",
      "target-arrow-shape": "triangle", "target-arrow-color": "data(tint)", "arrow-scale": dense ? 0.55 : 0.8,
      "transition-property": "opacity, width", "transition-duration": "160ms" } },
    { selector: 'edge[kind = "contains"]', style: { "line-style": "dotted", "line-fill": "solid" } },
    { selector: ".nb", style: { "min-zoomed-font-size": 0 } },
    { selector: "edge.nb", style: { opacity: 0.95, width: 2.4 } },
    { selector: ":selected", style: { "border-width": 4, "border-color": v("--focus"), "underlay-color": v("--focus"), "underlay-opacity": 0.3 } },
    { selector: "edge:selected", style: { width: 3, opacity: 1 } },
    { selector: ".dim", style: { opacity: 0.1 } },
    { selector: ".hl", style: { "min-zoomed-font-size": 0, "font-weight": 600 } },
    { selector: "edge.hl", style: { opacity: 0.95, width: 2.4 } },
    { selector: "node.nolabel", style: { "text-opacity": 0, "text-background-opacity": 0 } },
    { selector: `node.nolabel.nb, node.nolabel.hl, node.nolabel:selected, ${startSel}`, style: { "text-opacity": 1, "text-background-opacity": 0.86 } },
  ];
}

// In a big graph, a label too small to read is just a smudge: hide it until zoom makes it legible. Hovering or clicking a
// node still names it and its neighbours, and the start node is always named.
function labelsByZoom(cy, enabled, fontPx = 11, minPx = 8.5) {
  if (!enabled) return;
  const apply = () => cy.batch(() => cy.nodes().toggleClass("nolabel", cy.zoom() * fontPx < minPx));
  cy.on("zoom layoutstop resize", apply);
  apply();
}

// A graph canvas must follow its container: refit when the size changes (window resize, layout shift, tab switch).
function refitOnResize(cy, host, pad = 30) {
  if (host._ro) host._ro.disconnect();
  let t;
  host._ro = new ResizeObserver(() => {
    clearTimeout(t);
    t = setTimeout(() => { if (!cy.destroyed() && host.clientWidth > 0) { cy.resize(); cy.fit(undefined, pad); } }, 80);
  });
  host._ro.observe(host);
}

function attachZoom(cy, host) {
  host.querySelector(".zoom-ctl")?.remove();
  // Scrolling the page must not zoom the diagram by accident: the built-in wheel zoom is switched off, and the wheel zooms only with Ctrl/⌘ held
  // (a trackpad pinch counts as Ctrl+wheel). The + / − buttons always work, and a plain wheel scrolls the page as usual.
  cy.userZoomingEnabled(false);
  if (host._wheelZoom) host.removeEventListener("wheel", host._wheelZoom);
  host._wheelZoom = (e) => {
    if (!e.ctrlKey && !e.metaKey) return;
    e.preventDefault();
    const r = host.getBoundingClientRect();
    cy.zoom({ level: Math.max(cy.minZoom(), Math.min(cy.maxZoom(), cy.zoom() * Math.exp(-e.deltaY * 0.01))), renderedPosition: { x: e.clientX - r.left, y: e.clientY - r.top } });
  };
  host.addEventListener("wheel", host._wheelZoom, { passive: false });
  const el = document.createElement("div");
  el.className = "zoom-ctl";
  el.innerHTML = `<button type="button" data-z="in" aria-label="Zoom in"><svg viewBox="0 0 24 24" width="16" height="16" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round"><path d="M12 5v14M5 12h14"/></svg></button>
    <button type="button" data-z="out" aria-label="Zoom out"><svg viewBox="0 0 24 24" width="16" height="16" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round"><path d="M5 12h14"/></svg></button>`;
  el.addEventListener("click", (ev) => {
    const b = ev.target.closest("button"); if (!b) return;
    const f = b.dataset.z === "in" ? 1.35 : 1 / 1.35;
    cy.zoom({ level: cy.zoom() * f, renderedPosition: { x: host.clientWidth / 2, y: host.clientHeight / 2 } });
  });
  host.appendChild(el);
}

function graphLayout(g) {
  const pos = flowPositions(g);
  return { name: "preset", positions: (n) => pos[n.id()], fit: true, padding: 30 };
}

function renderGraph(r) {
  if (!window.cytoscape) { $("#cy").innerHTML = `<p class="muted pad">The graph library could not be loaded.</p>`; return; }
  const v = cyTheme();
  const g = r.graph || { nodes: [], edges: [] };
  if (state.cy) { state.cy.destroy(); state.cy = null; }
  $("#cy").innerHTML = "";
  if (!g.nodes.length) { $("#cy").innerHTML = `<p class="muted pad">Nothing outside the change depends on it.</p>`; return; }
  state.cy = cytoscape({
    container: $("#cy"),
    elements: cyElements(g, v, 34, (n) => ({ full: n.label })),
    style: cyStyle(g, v, "node[change]"),
    layout: graphLayout(g),
    wheelSensitivity: 0.25,
  });
  attachHover(state.cy, $("#cy"));
  attachZoom(state.cy, $("#cy"));
  refitOnResize(state.cy, $("#cy"), 30);
  labelsByZoom(state.cy, g.nodes.length > 24);
  state.cy.on("tap", (ev) => { if (ev.target === state.cy) state.cy.elements().removeClass("dim hl"); });
  state.cy.on("tap", "node", (ev) => {
    state.cy.elements().removeClass("hl").addClass("dim");
    ev.target.closedNeighborhood().removeClass("dim").addClass("hl");
    const d = ev.target.data();
    const next = ev.target.outgoers("node").map((n) => n.data("label"));
    $("#node-info").innerHTML = `
      <div><span class="repo-tag repo-${esc(d.repo)}">${esc(LAYER[d.repo] || d.repo)}</span> <span class="muted small">${esc(d.kind)}</span></div>
      <h3>${esc(d.label)}</h3>
      ${d.file && !d.file.startsWith("__") ? `<div class="loc">${esc(d.file)}${d.line ? ":" + d.line : ""}</div>` : ""}
      ${d.change ? `<p><b>Changed in this branch</b> (${esc(d.change)})</p>` : `<p class="muted">Depth ${d.depth ?? "-"} from the change${d.confidence != null ? `, confidence ${d.confidence}` : ""}</p>`}
      ${d.severity ? `<p><span class="sev sev-${esc(d.severity)}">${esc(SEV[d.severity] || d.severity)}</span> part of an issue</p>` : ""}
      ${next.length ? `<p class="muted">Affects next: ${next.slice(0, 8).map(esc).join(", ")}</p>` : ""}`;
  });
}

// ── flow layout (review impact graph) ────────────────────────────────────────
// Flow layout: A → B means A uses B, so callers sit on the left and the things they use on the right
// (Angular call → API endpoint → controller → … → database column).
function flowPositions(g) {
  const CAP = 14, PER = 16, DX = 150, SUB = 135, DY = 54;
  const ids = new Set(g.nodes.map((n) => n.id));
  const level = {};
  g.nodes.forEach((n) => { level[n.id] = 0; });
  const edges = g.edges.filter((e) => ids.has(e.source) && ids.has(e.target));
  for (let i = 0; i < CAP; i++) {
    let changed = false;
    for (const e of edges) if (level[e.target] < level[e.source] + 1 && level[e.source] < CAP) { level[e.target] = level[e.source] + 1; changed = true; }
    if (!changed) break;
  }
  const order = { webapp: 0, webapi: 1, database: 2, devdb: 2 };
  const byLevel = {};
  g.nodes.forEach((n) => (byLevel[level[n.id]] = byLevel[level[n.id]] || []).push(n));
  const levels = Object.keys(byLevel).map(Number).sort((a, b) => a - b);
  const tallest = Math.max(1, ...levels.map((l) => Math.min(PER, byLevel[l].length)));
  const pos = {};
  let x0 = 0;
  levels.forEach((l) => {
    const arr = byLevel[l].sort((a, b) => (order[a.repo] ?? 1) - (order[b.repo] ?? 1) || a.label.localeCompare(b.label));
    const rows = Math.min(PER, arr.length), subs = Math.max(1, Math.ceil(arr.length / PER));
    arr.forEach((n, i) => { pos[n.id] = { x: x0 + Math.floor(i / PER) * SUB, y: (i % PER) * DY + ((tallest - rows) * DY) / 2 }; });
    x0 += Math.max(DX, subs * SUB + 50);
  });
  return pos;
}

// ── code graph (Dependencies › Code graph) ─────────────────────────────────────
function exploreLayout(g) {
  const pos = flowPositions(g);
  return { name: "preset", positions: (n) => pos[n.id()], fit: true, padding: 30 };
}

function renderExploreGraph(g) {
  const box = $("#explore-graph");
  if (state.xcy) { state.xcy.destroy(); state.xcy = null; }
  $("#xcy").innerHTML = "";
  if (!g || !g.nodes.length || !window.cytoscape) { box.classList.add("hidden"); return; }
  box.classList.remove("hidden");
  const v = cyTheme();
  const nUp = g.nodes.filter((n) => n.side === "up").length, nDown = g.nodes.filter((n) => n.side === "down").length;
  $("#explore-note").textContent = `${g.nodes.length} items connected: ${nUp} depend on it, it depends on ${nDown}.`
    + (g.nodes.length > 60 ? " Hover a dot to see its name, scroll to zoom, or click a dot to highlight what it is connected to." : "")
    + (g.truncated ? " This is a large area, so only the closest items are shown. Choose a shorter distance or a more specific search to see less." : "");
  state.xcy = cytoscape({
    container: $("#xcy"),
    elements: cyElements(g, v, 26, (n) => ({ full: n.label })),
    style: cyStyle(g, v, 'node[side = "start"]'),
    layout: exploreLayout(g),
    wheelSensitivity: 0.25,
  });
  const cy = state.xcy;
  $("#xnode-info").classList.add("hidden");
  // Size the canvas to the picture: a wide chain does not need a tall, empty panel.
  const bb = cy.elements().boundingBox(), wide = $("#xcy").clientWidth || 800;
  const tall = Math.max(520, Math.round(window.innerHeight * 0.74));
  $("#xcy").style.height = g.nodes.length > 40 ? `${tall}px` : `${Math.round(Math.max(340, Math.min(640, wide * (bb.h / Math.max(bb.w, 1)) + 140)))}px`;
  cy.resize(); cy.fit(undefined, 30);
  attachHover(cy, $("#xcy"));
  attachZoom(cy, $("#xcy"));
  refitOnResize(cy, $("#xcy"), 30);
  labelsByZoom(cy, g.nodes.length > 24);
  cy.on("tap", "node", (ev) => {
    const n = ev.target, d = n.data();
    cy.elements().removeClass("hl").addClass("dim");
    n.closedNeighborhood().removeClass("dim").addClass("hl");
    const names = (col) => col.map((x) => x.data("full")).slice(0, 8).map(esc).join(", ");
    const usedBy = n.incomers("node"), uses = n.outgoers("node");
    $("#xnode-info").classList.remove("hidden");
    $("#xnode-info").innerHTML = `
      <div><span class="repo-tag repo-${esc(d.repo)}">${esc(LAYER[d.repo] || d.repo)}</span> <span class="muted small">${esc(d.kind)}</span></div>
      <h3>${esc(d.full)}</h3>
      ${d.file && !d.file.startsWith("__") ? `<div class="loc">${esc(d.file)}${d.line ? ":" + d.line : ""}</div>` : ""}
      ${usedBy.length ? `<p><b>Depends on it (${usedBy.length}):</b> <span class="muted">${names(usedBy)}${usedBy.length > 8 ? ", ..." : ""}</span></p>` : `<p class="muted">Nothing shown depends on this.</p>`}
      ${uses.length ? `<p><b>It depends on (${uses.length}):</b> <span class="muted">${names(uses)}${uses.length > 8 ? ", ..." : ""}</span></p>` : `<p class="muted">It depends on nothing shown.</p>`}
      ${d.side === "start" ? "" : `<button class="btn ghost sm" type="button" data-focus="${esc(d.id)}">Explore this item</button>`}`;
  });
  cy.on("tap", "edge", (ev) => {
    const e = ev.target.data();
    $("#xnode-info").classList.remove("hidden");
    $("#xnode-info").innerHTML = `<p><b>${esc(cy.getElementById(e.source).data("full"))}</b><br>depends on<br><b>${esc(cy.getElementById(e.target).data("full"))}</b></p>`;
  });
  cy.on("tap", (ev) => { if (ev.target === cy) { cy.elements().removeClass("dim hl"); $("#xnode-info").classList.add("hidden"); } });
}

async function explore(ev, focusId = "") {
  if (ev) ev.preventDefault();
  const q = $("#explore-q").value.trim();
  if (!q && !focusId) return;
  state.exploreFocus = focusId;
  $("#explore-out").innerHTML = `<div class="panel"><div class="panel-body muted">Searching…</div></div>`;
  try {
    const d = await api(`/api/explore?q=${encodeURIComponent(q)}&depth=${$("#explore-depth").value}&dir=${$("#explore-dir").value}${focusId ? "&id=" + encodeURIComponent(focusId) : ""}`);
    if (!d.matches.length) { renderExploreGraph(null); $("#explore-out").innerHTML = `<div class="panel"><div class="panel-body muted">Nothing matches "${esc(q)}".</div></div>`; return; }
    state.exploreData = d;
    if (focusId) $("#explore-q").value = d.matches[0].name;
    renderExploreGraph(d.graph);
    const byRepo = {};
    d.impacted.forEach((i) => (byRepo[i.repo] = byRepo[i.repo] || []).push(i));
    const row = (i, extra = "") => `<tr>${extra}<td>${esc(i.kind)}</td><td><code>${esc(i.name)}</code></td><td class="loc">${esc(i.file)}${i.line ? ":" + i.line : ""}</td></tr>`;
    const focusBtn = (m) => `<td><button class="btn ghost sm" type="button" data-focus="${esc(m.id)}">Graph</button></td>`;
    $("#explore-out").innerHTML = `<details class="more"><summary>Show as tables</summary><div class="more-body">
      <section class="doc-section"><header><h3>Matched <span class="count">${d.matches.length}</span></h3></header><div class="tbl-wrap"><table class="tbl-fit"><tbody>${d.matches.map((m) => row(m, `<td><span class="repo-tag repo-${esc(m.repo)}">${esc(LAYER[m.repo] || m.repo)}</span></td>`) .replace("</tr>", `${d.matches.length > 1 ? focusBtn(m) : ""}</tr>`)).join("")}</tbody></table></div></section>
      ${Object.entries(byRepo).map(([repo, items]) => `<section class="doc-section"><header><h3>${esc(LAYER[repo] || repo)} <span class="count">${pl(items.length, "dependent")}</span></h3></header><div class="tbl-wrap"><table class="tbl-fit"><thead><tr><th class="num">Depth</th><th>Kind</th><th>Name</th><th>Where</th></tr></thead><tbody>${items.map((i) => row(i, `<td class="num">${i.depth}</td>`)).join("")}</tbody></table></div></section>`).join("")}</div></details>`;
  } catch (e) { renderExploreGraph(null); $("#explore-out").innerHTML = `<p class="error">${esc(e.message)}</p>`; }
}
const FM_ICON = { data: `<svg viewBox="0 0 24 24" width="16" height="16" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><ellipse cx="12" cy="6" rx="7" ry="3"/><path d="M5 6v12c0 1.7 3.1 3 7 3s7-1.3 7-3V6M5 12c0 1.7 3.1 3 7 3s7-1.3 7-3"/></svg>` };

// ── wiring ───────────────────────────────────────────────────────────────────
document.addEventListener("DOMContentLoaded", async () => {
  $$(".seg-btn[data-mode]").forEach((b) => b.addEventListener("click", () => setMode(b.dataset.mode)));
  $$(".nav-item").forEach((n) => n.addEventListener("click", () => { clearTimeout(state.pollTimer); showView(n.dataset.view); loadHistory(); }));
  $("#repo-select").addEventListener("change", loadBranches);
  $("#review-form").addEventListener("submit", submitReview);
  const isMac = /Mac|iPhone|iPad/.test(navigator.platform || navigator.userAgent);
  if (!isMac) $("#run-kbd").textContent = "Ctrl ↵";
  $("#review-form").addEventListener("keydown", (e) => {
    if (e.key === "Enter" && (isMac ? e.metaKey : e.ctrlKey)) { e.preventDefault(); $("#review-form").requestSubmit(); }
  });
  $("#promo-map").addEventListener("click", () => { clearTimeout(state.pollTimer); showView("map-view"); $("#map-q").focus(); });
  $("#explore-form").addEventListener("submit", (ev) => explore(ev));
  $("#xchecklist-btn").addEventListener("click", () => {
    const d = state.exploreData, f = state.exploreFocus;
    if (!d) return;
    window.depmap.openAsChecklist(f ? d.matches[0].name : $("#explore-q").value.trim(), f);
  });
  const XQ = ["CpNewHire", "AcfdBinding", "Shrinkage"];
  $("#explore-out").innerHTML = `<div class="fm-none"><span class="fm-detail-ico" aria-hidden="true">${FM_ICON.data}</span><b>Search the code graph</b><p>Type a table, column, API route, stored procedure or class name. You will see what depends on it and what it depends on, down to the method.</p>
    <div class="fm-suggest"><span class="fm-sg-l">Try</span>${XQ.map((q) => `<button type="button" class="fm-sg" data-xq="${esc(q)}">${esc(q)}</button>`).join("")}</div></div>`;
  $("#explore-out").addEventListener("click", (ev) => { const b = ev.target.closest("[data-xq]"); if (b) { $("#explore-q").value = b.dataset.xq; explore(null); } });
  $("#explore-dir").addEventListener("change", () => explore(null, state.exploreFocus || ""));
  $("#explore-depth").addEventListener("change", () => explore(null, state.exploreFocus || ""));
  $("#xfit-btn").addEventListener("click", () => state.xcy?.fit(undefined, 20));
  document.addEventListener("click", (ev) => {
    const b = ev.target.closest("[data-focus]");
    if (b) explore(null, b.dataset.focus);
  });
  $("#fit-btn").addEventListener("click", () => state.cy?.fit(undefined, 20));
  $("#theme-btn").addEventListener("click", toggleTheme);
  $("#menu-btn").addEventListener("click", toggleRail);
  $("#rail-close").addEventListener("click", () => (railIsOverlay() ? closeRail() : setRailClosed(true)));
  const shortcut = isMac ? "⌘\\" : "Ctrl+\\";
  $("#rail-close").title = `Close sidebar (${shortcut})`; $("#menu-btn").title = `Open sidebar (${shortcut})`;
  $("#menu-btn").setAttribute("aria-expanded", String(!document.documentElement.classList.contains("rail-collapsed")));
  document.addEventListener("keydown", (e) => { if (e.key === "\\" && (isMac ? e.metaKey : e.ctrlKey)) { e.preventDefault(); toggleRail(); } });
  $("#scrim").addEventListener("click", closeRail);
  $$("#tabs button").forEach((b) => b.addEventListener("click", () => {
    state.tab = b.dataset.tab;
    $$("#tabs button").forEach((x) => x.classList.toggle("active", x === b));
    $$(".pane").forEach((p) => p.classList.toggle("hidden", p.dataset.pane !== state.tab));
    if (state.tab === "graph" && state.current?.result) renderGraph(state.current.result);
  }));
  const params = new URLSearchParams(location.search);
  const open = params.get("review"), exploreQ = params.get("explore");
  showView("new-view");
  try { await loadStatus(); } catch (e) { console.error(e); }
  await loadHistory();
  loadBranches();
  if (open) openReview(open);
  else if (exploreQ) { showView("explore-view"); $("#explore-q").value = exploreQ; explore(null); }
  else window.depmap?.route(params);   // ?map=… / ?explore=… links open the Dependencies views
});
