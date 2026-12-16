"use strict";
/* Dependencies: the Dependency map (Product team · Developers) and the Code graph.
 *
 * Product team: whole features in plain words, no layers. Which other features depend on the one you are changing, an
 * optional AI read of a planned change, and notes for the PBI.
 * Developers: the code units of a feature in the layers a request travels (screens → client services → API → business
 * logic → procedures → tables). Select a unit to see what breaks if it changes (above it) and what it relies on (below
 * it), the evidence behind every link, the tests that cover it, and a merge checklist.
 * Code graph: one symbol and everything connected to it, in the same layers, down to the method.
 *
 * Uses the helpers of app.js ($, $$, esc, api, toast, pl, setCrumbs, showView, cyTheme, attachZoom, refitOnResize).
 */
(() => {
  // ── shared vocabulary ───────────────────────────────────────────────────────────────────────────────────────────
  const LAYERS = [
    { id: "screen", title: "Screens", sub: "Angular components" },
    { id: "client", title: "Client services", sub: "TypeScript services & models" },
    { id: "api", title: "API endpoints", sub: "ASP.NET controllers" },
    { id: "logic", title: "Business logic", sub: "Services & data access" },
    { id: "sql", title: "Procedures & views", sub: "SQL Server" },
    { id: "table", title: "Tables & columns", sub: "SQL Server schema" },
  ];
  const LAYER_BY_ID = Object.fromEntries(LAYERS.map((l) => [l.id, l]));
  const KIND_NAME = {
    ts_class: "Class", ts_method: "Method", ts_prop: "Property", http_call: "HTTP call", ng_template: "Template", ts_model: "Model",
    ts_enum: "Enum", cs_type: "Class", cs_method: "Method", cs_property: "Property", cs_field: "Field", cs_enum: "Enum",
    api_endpoint: "Endpoint", db_table: "Table", db_column: "Column", db_proc: "Procedure", db_view: "View", db_function: "Function",
    db_trigger: "Trigger", db_type: "Table type", db_type_column: "Type column",
  };
  const LINK_TEXT = {
    calls: "calls", uses: "uses", fetches: "calls the API", handled_by: "is handled by", returns: "returns", accepts: "accepts",
    maps_field: "maps a field to", maps_type: "maps to", reads: "reads", renders: "renders", dispatches: "is implemented by",
    implements: "implements", maps_to: "is mapped to", references: "references", foreign_key: "has a foreign key to", contains: "contains",
  };
  const ICON = {
    back: `<svg viewBox="0 0 24 24" width="16" height="16" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M15 5l-7 7 7 7"/></svg>`,
    out: `<svg viewBox="0 0 24 24" width="15" height="15" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M7 17L17 7M9 7h8v8"/></svg>`,
    copy: `<svg viewBox="0 0 24 24" width="14" height="14" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><rect x="8" y="8" width="12" height="12" rx="2.5"/><path d="M16 8V6a2 2 0 0 0-2-2H6a2 2 0 0 0-2 2v8a2 2 0 0 0 2 2h2"/></svg>`,
    fit: `<svg viewBox="0 0 24 24" width="15" height="15" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M4 9V5a1 1 0 0 1 1-1h4M15 4h4a1 1 0 0 1 1 1v4M20 15v4a1 1 0 0 1-1 1h-4M9 20H5a1 1 0 0 1-1-1v-4"/></svg>`,
    target: `<svg viewBox="0 0 24 24" width="15" height="15" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><circle cx="12" cy="12" r="7.5"/><circle cx="12" cy="12" r="2.5"/><path d="M12 2v3M12 19v3M2 12h3M19 12h3"/></svg>`,
    search: `<svg viewBox="0 0 24 24" width="22" height="22" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" aria-hidden="true"><circle cx="11" cy="11" r="6.5"/><path d="M20 20l-4.2-4.2"/></svg>`,
    layers: `<svg viewBox="0 0 24 24" width="22" height="22" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M12 3l9 5-9 5-9-5 9-5z"/><path d="M3 13l9 5 9-5"/></svg>`,
    flask: `<svg viewBox="0 0 24 24" width="16" height="16" fill="none" stroke="currentColor" stroke-width="1.9" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M9 3h6M10 3v6l-5.5 9.5A1.7 1.7 0 0 0 6 21h12a1.7 1.7 0 0 0 1.5-2.5L14 9V3"/><path d="M7.5 15h9"/></svg>`,
    yes: `<svg viewBox="0 0 24 24" width="22" height="22" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M12 3.5l9.5 16.5h-19L12 3.5z"/><path d="M12 10v4.5M12 17.4v.1"/></svg>`,
    possibly: `<svg viewBox="0 0 24 24" width="22" height="22" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><circle cx="12" cy="12" r="9"/><path d="M9.6 9.4a2.5 2.5 0 1 1 3.6 2.2c-.8.4-1.2 1-1.2 1.9M12 17v.1"/></svg>`,
    no: `<svg viewBox="0 0 24 24" width="22" height="22" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><circle cx="12" cy="12" r="9"/><path d="M8 12.5l2.7 2.7L16.3 9.6"/></svg>`,
  };
  const RISK_TEXT = { high: "High risk", medium: "Medium risk", low: "Low risk", none: "Nothing depends on it" };
  const reduceMotion = () => matchMedia("(prefers-reduced-motion: reduce)").matches;
  const today = () => new Date().toLocaleDateString(undefined, { day: "numeric", month: "short", year: "numeric" });
  const slug = (s) => String(s || "").toLowerCase().replace(/[^a-z0-9]+/g, "-").replace(/^-|-$/g, "") || "feature";
  const baseName = (f) => (f || "").split("/").pop();
  const loc = (file, line) => (file ? `${file}${line ? ":" + line : ""}` : "");
  const plural = (n, one, many = one + "s") => `${n} ${n === 1 ? one : many}`;
  const mapMode = () => $("#map-mode").value;
  const recents = () => { try { return JSON.parse(localStorage.getItem("prr-fm-recent") || "[]"); } catch { return []; } };
  const remember = (q) => { try { localStorage.setItem("prr-fm-recent", JSON.stringify([q, ...recents().filter((x) => x !== q)].slice(0, 5))); } catch {} };

  async function copyText(text, msg) {
    try { await navigator.clipboard.writeText(text); }
    catch { const t = Object.assign(document.createElement("textarea"), { value: text }); document.body.append(t); t.select(); document.execCommand("copy"); t.remove(); }
    toast(msg);
  }
  function download(text, name) {
    const a = Object.assign(document.createElement("a"), { href: URL.createObjectURL(new Blob([text], { type: "text/plain" })), download: name });
    a.click(); URL.revokeObjectURL(a.href);
  }
  function reveal(el) {
    requestAnimationFrame(() => requestAnimationFrame(() => el?.scrollIntoView({ behavior: reduceMotion() ? "auto" : "smooth", block: "start" })));
  }
  // Cytoscape 3.35 stops drawing an element whose `data(...)` style mapping has no value, so styles read data through
  // functions with a fallback instead.
  const fx = (key, fallback) => (ele) => ele.data(key) ?? fallback;
  let measureCtx = null;
  function textWidth(text, size, weight) {
    measureCtx ||= document.createElement("canvas").getContext("2d");
    measureCtx.font = `${weight} ${size}px ${getComputedStyle(document.body).fontFamily}`;
    return Math.ceil(measureCtx.measureText(String(text ?? "")).width);
  }
  const skeleton = (label) => `<div class="dm-skel" aria-busy="true" aria-label="${esc(label)}"><div class="dm-skel-bar"></div><div class="dm-skel-grid"><i></i><i></i></div></div>`;
  const emptyState = (icon, title, text, extra = "") => `<div class="dm-empty"><span class="dm-empty-ico" aria-hidden="true">${icon}</span><b>${title}</b><p>${text}</p>${extra}</div>`;
  const chips = (label, list, attr) => list.length ? `<span class="dm-chips-l">${esc(label)}</span>${list.map((q) => `<button type="button" class="dm-chip" ${attr}="${esc(q)}">${esc(q)}</button>`).join("")}` : "";

  // ═════════════════════════════════════════════════════════════════════════════════════════════════════════════════
  // Lane graph: units placed in their layer columns, links drawn by Cytoscape, cards drawn as HTML over the canvas
  // (crisp at any zoom, themed by CSS). Cytoscape nodes are transparent hit areas the same size as the cards.
  // ═════════════════════════════════════════════════════════════════════════════════════════════════════════════════
  const SIDE_RANK = { start: 0, up: 1, both: 2, down: 3 };

  function laneLayout(model, o) {
    const W = o.w, H = o.h, GY = 14, GX = 76, SUBX = 18, TOP = 78, PAD = 26;
    const order = model.layers.map((l) => l.id);
    const lanes = model.layers.map((l) => ({ ...l, items: model.nodes.filter((n) => n.layer === l.id) })).filter((l) => l.items.length);
    const nb = {};
    model.links.forEach((l) => { (nb[l.source] ||= []).push(l.target); (nb[l.target] ||= []).push(l.source); });
    const total = model.nodes.length, maxRows = total <= 40 ? 12 : total <= 100 ? 14 : 16;
    const y = {};
    const assign = (lane) => { const rows = Math.min(maxRows, lane.items.length); lane.items.forEach((n, i) => { y[n.id] = rows > 1 ? (i % rows) / (rows - 1) : 0.5; }); };
    lanes.forEach((lane) => {
      lane.items.sort((a, b) => (b.start ? 1 : 0) - (a.start ? 1 : 0) || (SIDE_RANK[a.side] ?? 2) - (SIDE_RANK[b.side] ?? 2) || (a.depth ?? 0) - (b.depth ?? 0) || a.label.localeCompare(b.label));
      assign(lane);
    });
    for (let pass = 0; pass < 8; pass++) {   // order each column by where its neighbours sit, sweeping both ways
      (pass % 2 ? [...lanes].reverse() : lanes).forEach((lane) => {
        const score = (n) => { const xs = (nb[n.id] || []).map((o2) => y[o2]).filter((v) => v != null); return xs.length ? xs.reduce((a, v) => a + v, 0) / xs.length : y[n.id]; };
        const sc = Object.fromEntries(lane.items.map((n) => [n.id, score(n)]));
        lane.items.sort((a, b) => sc[a.id] - sc[b.id] || a.label.localeCompare(b.label));
        assign(lane);
      });
    }
    const rowsOf = (lane) => Math.min(maxRows, lane.items.length);
    const tallest = Math.max(1, ...lanes.map(rowsOf)), colH = tallest * (H + GY) - GY;
    const pos = {};
    let x = PAD;
    lanes.forEach((lane) => {
      const rows = rowsOf(lane), subs = Math.ceil(lane.items.length / rows);
      lane.x = x; lane.w = subs * W + (subs - 1) * SUBX;
      const off = (colH - (rows * (H + GY) - GY)) / 2;
      lane.items.forEach((n, i) => {
        const sub = Math.floor(i / rows), row = i % rows;
        pos[n.id] = { x: x + sub * (W + SUBX) + W / 2, y: TOP + off + row * (H + GY) + H / 2, lane: lane.id, sub };
      });
      x += lane.w + GX;
    });
    return { lanes, pos, W: x - GX + PAD, H: TOP + colH + PAD, order, cardW: W, cardH: H };
  }

  function laneStyle(v) {
    const edge = v("--dm-edge"), up = v("--dm-up"), down = v("--dm-down");
    return [
      { selector: "node", style: { "z-index-compare": "manual", "z-index": 3, shape: "round-rectangle", width: fx("w", 1), height: fx("h", 1), "background-opacity": 0, "border-width": 0, label: "", "overlay-opacity": 0 } },
      { selector: "node.anchor", style: { width: 1, height: 1, events: "no" } },
      { selector: "edge", style: { "z-index-compare": "manual", "z-index": 1, width: 1.4, "curve-style": "round-taxi", "taxi-direction": "horizontal", "taxi-turn": "50%", "taxi-radius": 10,
        "line-color": edge, "target-arrow-shape": "triangle", "target-arrow-color": edge, "arrow-scale": 0.8, opacity: 0.85, "overlay-padding": 4, "overlay-opacity": 0,
        "transition-property": "opacity, line-color, width", "transition-duration": "160ms" } },
      { selector: "edge.same", style: { "curve-style": "unbundled-bezier", "control-point-distances": fx("bow", 0), "control-point-weights": 0.5, "source-endpoint": "50% 0%", "target-endpoint": "50% 0%" } },
      { selector: "edge[?inferred]", style: { "line-style": "dashed", "line-dash-pattern": [5, 4] } },
      { selector: 'edge[kind = "contains"]', style: { "line-style": "dotted", "target-arrow-shape": "none", width: 1.1 } },
      { selector: "edge.up", style: { "line-color": up, "target-arrow-color": up, width: 2.4, opacity: 1, "z-index": 2 } },
      { selector: "edge.down", style: { "line-color": down, "target-arrow-color": down, width: 2.4, opacity: 1, "z-index": 2 } },
      { selector: "edge.pick", style: { width: 3.4, opacity: 1, "z-index": 2, "line-color": v("--focus"), "target-arrow-color": v("--focus") } },
      { selector: "edge.dim", style: { opacity: 0.08 } },
      { selector: "edge.faded", style: { opacity: 0.12 } },
      { selector: "edge.hover", style: { opacity: 1, width: 2.2 } },
    ];
  }

  // `model`: { layers, nodes: [{ id, label, sub, file, line, layer, start, side, depth, warn, badge }], links: [{ id, source, target, inferred, kind }] }
  function laneGraph(host, model, o = {}) {
    if (host._lg) host._lg.destroy();
    host.innerHTML = "";
    if (!window.cytoscape) { host.innerHTML = `<p class="muted dm-pad">The graph library could not be loaded.</p>`; return null; }
    const L = laneLayout(model, { w: o.w || 228, h: o.h || 56 });
    const v = cyTheme();
    const sameCol = (a, b) => L.pos[a] && L.pos[b] && L.pos[a].lane === L.pos[b].lane && L.pos[a].sub === L.pos[b].sub;
    const elements = [
      { data: { id: "__a0", w: 1, h: 1 }, position: { x: 0, y: 0 }, classes: "anchor" },
      { data: { id: "__a1", w: 1, h: 1 }, position: { x: L.W, y: L.H }, classes: "anchor" },
      ...model.nodes.filter((n) => L.pos[n.id]).map((n) => ({ data: { id: n.id, w: L.cardW, h: L.cardH }, position: { x: L.pos[n.id].x, y: L.pos[n.id].y } })),
      ...model.links.filter((l) => L.pos[l.source] && L.pos[l.target]).map((l) => {
        const same = sameCol(l.source, l.target);
        const bow = same ? Math.min(90, 34 + Math.abs(L.pos[l.source].y - L.pos[l.target].y) / 5) * (L.pos[l.target].y > L.pos[l.source].y ? -1 : 1) : 0;
        return { data: { id: l.id, source: l.source, target: l.target, inferred: !!l.inferred, kind: l.kind || "", bow }, classes: same ? "same" : "" };
      }),
    ];
    const cy = cytoscape({ container: host, elements, style: laneStyle(v), layout: { name: "preset", fit: false }, minZoom: 0.12, maxZoom: 2.4,
      boxSelectionEnabled: false, autoungrabify: true, autounselectify: true });
    const under = document.createElement("div"), over = document.createElement("div");
    under.className = "dm-layer dm-under"; over.className = "dm-layer dm-over";
    under.style.width = over.style.width = `${L.W}px`; under.style.height = over.style.height = `${L.H}px`;
    under.innerHTML = L.lanes.map((lane) => `<div class="dm-band" data-layer="${esc(lane.id)}" style="left:${lane.x - 14}px;width:${lane.w + 28}px;height:${L.H - 12}px">
        <div class="dm-band-h"><i></i><b>${esc(lane.title)}</b><span>${lane.items.length}</span></div><small>${esc(lane.sub || "")}</small></div>`).join("");
    over.innerHTML = model.nodes.filter((n) => L.pos[n.id]).map((n) => {
      const p = L.pos[n.id];
      return `<div class="dm-card${n.start ? " is-start" : ""}" data-id="${esc(n.id)}" data-layer="${esc(n.layer)}" data-side="${esc(n.side || "")}"
          style="left:${p.x - L.cardW / 2}px;top:${p.y - L.cardH / 2}px;width:${L.cardW}px;height:${L.cardH}px">
        <div class="dm-card-name">${esc(n.label)}</div>
        <div class="dm-card-sub">${n.badge ? `<span class="dm-card-badge${n.start ? " start" : ""}">${esc(n.badge)}</span>` : ""}<span class="dm-card-meta">${esc(n.sub || "")}</span>${n.warn ? `<i class="dm-card-warn" title="${esc(n.warn)} untraced"></i>` : ""}</div></div>`;
    }).join("");
    host.prepend(under); host.append(over);
    const sync = () => { const p = cy.pan(), z = cy.zoom(), t = `translate(${p.x}px, ${p.y}px) scale(${z})`; under.style.transform = over.style.transform = t; host.classList.toggle("dm-far", z < 0.42); };
    cy.on("viewport resize", sync);
    const card = (id) => over.querySelector(`.dm-card[data-id="${CSS.escape(id)}"]`);
    const fit = () => {
      cy.resize(); cy.fit(undefined, 18);
      if (cy.zoom() < 0.56) {   // a big map: open readable at the top left, where the layers are named and a request starts
        cy.viewport({ zoom: 0.64, pan: { x: 10, y: 8 } });
      }
      sync();
    };
    // hover: name in full, links of the unit lit
    const tip = document.createElement("div");
    tip.className = "dm-tip hidden"; host.append(tip);
    const byId = Object.fromEntries(model.nodes.map((n) => [n.id, n]));
    cy.on("mouseover", "node", (ev) => {
      const n = byId[ev.target.id()]; if (!n) return;
      host.style.cursor = "pointer"; card(n.id)?.classList.add("hover"); ev.target.connectedEdges().addClass("hover");
      tip.innerHTML = `<b>${esc(n.label)}</b>${n.file ? `<span>${esc(loc(n.file, n.line))}</span>` : ""}`;
      tip.classList.remove("hidden");
    });
    cy.on("mousemove", (ev) => {
      if (tip.classList.contains("hidden")) return;
      const r = host.getBoundingClientRect(), x = ev.originalEvent.clientX - r.left, y = ev.originalEvent.clientY - r.top;
      tip.style.left = `${Math.max(8, Math.min(x + 16, r.width - tip.offsetWidth - 8))}px`;
      tip.style.top = `${Math.max(8, Math.min(y + 18, r.height - tip.offsetHeight - 8))}px`;
    });
    cy.on("mouseout", "node", (ev) => { host.style.cursor = ""; card(ev.target.id())?.classList.remove("hover"); ev.target.connectedEdges().removeClass("hover"); tip.classList.add("hidden"); });
    cy.on("mouseover", "edge", () => { host.style.cursor = "pointer"; });
    cy.on("mouseout", "edge", () => { host.style.cursor = ""; });

    const api2 = {
      cy, layout: L,
      /** Highlight a unit's chain: above it (breaks if it changes) and below it (what it relies on). */
      select(id, edgeId = "") {
        cy.elements().removeClass("up down dim pick");
        over.querySelectorAll(".dm-card").forEach((c) => c.classList.remove("sel", "up", "down", "dim"));
        host.classList.toggle("has-sel", !!(id || edgeId));
        if (edgeId) {
          const e = cy.getElementById(edgeId); if (e.empty()) return;
          cy.elements().not(e).not(e.connectedNodes()).addClass("dim");
          e.addClass("pick");
          over.querySelectorAll(".dm-card").forEach((c) => c.classList.toggle("dim", c.dataset.id !== e.source().id() && c.dataset.id !== e.target().id()));
          return;
        }
        if (!id) return;
        const n = cy.getElementById(id); if (n.empty()) return;
        const up = n.predecessors(), down = n.successors();
        cy.elements().addClass("dim");
        n.removeClass("dim"); up.removeClass("dim").addClass("up"); down.removeClass("dim").addClass("down");
        const upIds = new Set(up.nodes().map((x) => x.id())), downIds = new Set(down.nodes().map((x) => x.id()));
        over.querySelectorAll(".dm-card").forEach((c) => {
          const cid = c.dataset.id, u = upIds.has(cid), d = downIds.has(cid);
          c.classList.toggle("sel", cid === id); c.classList.toggle("up", u && !d); c.classList.toggle("down", d && !u);
          if (u && d) c.classList.add("up", "down");
          c.classList.toggle("dim", cid !== id && !u && !d);
        });
      },
      chain(id) {
        const n = cy.getElementById(id);
        return n.empty() ? { up: [], down: [] } : { up: n.predecessors().nodes().map((x) => x.id()), down: n.successors().nodes().map((x) => x.id()) };
      },
      /** Fade the units that do not pass `keep` (filter text, side filter); links between faded units fade too. */
      fade(keep) {
        const ok = new Set(model.nodes.filter(keep).map((n) => n.id));
        over.querySelectorAll(".dm-card").forEach((c) => c.classList.toggle("faded", !ok.has(c.dataset.id)));
        cy.edges().forEach((e) => e.toggleClass("faded", !ok.has(e.source().id()) || !ok.has(e.target().id())));
        return ok.size;
      },
      focus(id) {
        const n = cy.getElementById(id); if (n.empty()) return;
        cy.animate({ center: { eles: n }, zoom: Math.max(cy.zoom(), 0.8) }, { duration: reduceMotion() ? 0 : 280 });
      },
      fit,
      /** Bring a layer column into view. */
      panToLane(id) {
        const lane = L.lanes.find((l) => l.id === id); if (!lane) return;
        const z = Math.max(cy.zoom(), 0.64);
        cy.animate({ zoom: z, pan: { x: host.clientWidth / 2 - (lane.x + lane.w / 2) * z, y: cy.pan().y } }, { duration: reduceMotion() ? 0 : 320 });
      },
      restyle() { cy.style(laneStyle(cyTheme())); },
      destroy() { cy.destroy(); host._ro?.disconnect(); host._lg = null; },
    };
    host._lg = api2;
    attachZoom(cy, host);
    if (host._ro) host._ro.disconnect();
    let t;
    host._ro = new ResizeObserver(() => { clearTimeout(t); t = setTimeout(() => { if (!cy.destroyed() && host.clientWidth > 0) { cy.resize(); sync(); } }, 80); });
    host._ro.observe(host);
    requestAnimationFrame(fit);
    return api2;
  }

  // Shared combobox: type-ahead that never blocks a plain search (Enter without picking runs the search).
  function combo(input, list, { fetch, pick, render }) {
    let items = [], active = -1, seq = 0, timer;
    const close = () => { list.classList.add("hidden"); input.setAttribute("aria-expanded", "false"); input.removeAttribute("aria-activedescendant"); active = -1; };
    const paint = () => {
      list.innerHTML = items.map((it, i) => `<li role="option" id="${list.id}-o${i}" class="dm-opt${i === active ? " active" : ""}" data-i="${i}" aria-selected="${i === active}">${render(it)}</li>`).join("");
      list.classList.toggle("hidden", !items.length);
      input.setAttribute("aria-expanded", String(!!items.length));
      if (active >= 0) input.setAttribute("aria-activedescendant", `${list.id}-o${active}`); else input.removeAttribute("aria-activedescendant");
    };
    input.addEventListener("input", () => {
      clearTimeout(timer);
      const q = input.value.trim();
      if (q.length < 2) { items = []; close(); return; }
      timer = setTimeout(async () => {
        const my = ++seq;
        try { const got = await fetch(q); if (my !== seq || input.value.trim() !== q) return; items = got; active = -1; paint(); } catch { /* suggestions are optional */ }
      }, 140);
    });
    input.addEventListener("keydown", (ev) => {
      if (list.classList.contains("hidden") || !items.length) return;
      if (ev.key === "ArrowDown") { ev.preventDefault(); active = (active + 1) % items.length; paint(); }
      else if (ev.key === "ArrowUp") { ev.preventDefault(); active = (active - 1 + items.length) % items.length; paint(); }
      else if (ev.key === "Enter" && active >= 0) { ev.preventDefault(); const it = items[active]; close(); pick(it); }
      else if (ev.key === "Escape") { ev.preventDefault(); close(); }
    });
    list.addEventListener("mousedown", (ev) => {
      const li = ev.target.closest("[data-i]"); if (!li) return;
      ev.preventDefault(); const it = items[+li.dataset.i]; close(); pick(it);
    });
    input.addEventListener("blur", () => setTimeout(close, 120));
    return { close };
  }

  // ═════════════════════════════════════════════════════════════════════════════════════════════════════════════════
  // Page shell: audience switch, search, suggestions, routing
  // ═════════════════════════════════════════════════════════════════════════════════════════════════════════════════
  const SUB_TEXT = {
    product: "Planning a change? Name the feature and, if you like, describe the change. You will see which other features depend on it, ready to list in the PBI.",
    developer: "Changing code? See every unit in the chain, layer by layer: what breaks if it changes, what it relies on, the evidence for each link and the tests to run. Copy it as a merge checklist.",
  };
  const HOW = {
    product: [["Name your feature", "Use the name people know it by, such as “planning workspace”."], ["See what depends on it", "Other features that use it, share parts with it or rely on it, as a connected map."], ["Describe the change", "Get a plain-language read on what it could reach and what to confirm before you build."]],
    developer: [["Search a feature or unit", "A screen, controller, service, procedure or table."], ["Follow the chain", "Select a unit: rose shows what breaks if it changes, green what it relies on."], ["Check before you merge", "Every link shows its evidence. Tick what applies and copy the checklist."]],
  };
  let examples = ["scenario", "capacity plan", "shrinkage"];

  function crumbs(extra) { setCrumbs(["Dependency map", mapMode() === "developer" ? "Developers" : "Product team", ...(extra ? [extra] : [])]); }

  function howItWorks(mode) {
    return `<ol class="dm-how">${HOW[mode].map(([t, p], i) => `<li><span class="dm-how-n">${i + 1}</span><div><b>${esc(t)}</b><p>${esc(p)}</p></div></li>`).join("")}</ol>`;
  }

  function paintSuggest() {
    const product = mapMode() !== "developer" && wf.list.length;
    const rec = recents().filter((q) => !product || matchWorkflows(q).length);
    $("#map-suggest").innerHTML = chips(rec.length ? "Recent" : "Try", rec.length ? rec : examples, "data-q");
  }

  // The Product team pages are for planning a PBI: the review history, repository baselines and AI/Azure status belong to
  // code review, so they are left out there.
  const syncChrome = () => document.body.classList.toggle("product-clean", state.view === "map-view" && mapMode() === "product");

  function setMapMode(mode) {
    $("#map-mode").value = mode;
    $$("[data-mapmode]").forEach((b) => { const on = b.dataset.mapmode === mode; b.classList.toggle("active", on); b.setAttribute("aria-selected", String(on)); });
    $$("#map-view .product-only").forEach((el) => el.classList.toggle("hidden", mode !== "product"));
    $("#map-go").textContent = mode === "product" ? "Check impact" : "Map it";
    $("#map-sub").textContent = SUB_TEXT[mode];
    $("#map-q").placeholder = mode === "product" ? "Search a feature, for example planning workspace" : "Search a screen, controller, service, procedure or table";
    $("#map-q-label").textContent = mode === "product" ? "Feature you are working on" : "Feature or code unit";
    paintSuggest();
    syncChrome();
    if (state.view === "map-view") crumbs();
  }

  function mapHome() {
    imp.query = ""; imp.workflow = ""; imp.fallback = false; imp.data = null; imp.assess = null; dev.data = null; dev.query = "";
    $("#map-q").value = ""; $("#map-desc").value = "";
    $("#map-found").classList.add("hidden");
    crumbs();
    if (mapMode() === "developer") { $("#map-out").innerHTML = howItWorks("developer"); $("#map-q").focus(); return; }
    renderWorkflowHome();
    requestAnimationFrame(() => $("#map-view").scrollIntoView({ block: "start" }));
  }
  function mapBack() { if (history.state?.mapwf && mapMode() !== "developer") history.back(); else mapHome(); }

  function resultBar(title, { pill = "", actions = "" } = {}) {
    return `<nav class="dm-bar" aria-label="Result"><button type="button" class="dm-back" data-mapback>${ICON.back}<span>${mapMode() === "developer" ? "New search" : "All features"}</span></button>
      <h2 class="dm-bar-title">${esc(title || "")}</h2>${pill}<span class="dm-bar-actions">${actions}</span></nav>`;
  }
  const riskPill = (level, text) => level ? `<span class="dm-pill risk-${esc(level)}"><i></i>${esc(text)}</span>` : "";

  function foundBox(d, query, kindOf) {
    const found = $("#map-found");
    if (!(d.found?.length > 1)) { found.classList.add("hidden"); return; }
    const picked = new Set(d.chosen || []);
    found.innerHTML = `<details class="dm-found-box"${dev.foundOpen ? " open" : ""}><summary><span>Built around <b>${d.found.filter((f) => picked.has(f.id)).length}</b> of ${d.found.length} matches for “${esc(query)}”</span><span class="dm-link">Change</span></summary>
      <div class="dm-found-list">${d.found.map((f) => `<label class="dm-found-chip"><input type="checkbox" data-pick="${esc(f.id)}" ${picked.has(f.id) ? "checked" : ""}> ${esc(f.label)}${kindOf && f.kind ? `<span class="muted">${esc(f.kind)}</span>` : ""}</label>`).join("")}</div></details>`;
    found.classList.remove("hidden");
  }

  const runMap = (ev, ids = "") => (mapMode() === "product" ? runImpact(ev, ids) : runDev(ev, ids));

  // ═════════════════════════════════════════════════════════════════════════════════════════════════════════════════
  // Developers: the chain of code units, layer by layer
  // ═════════════════════════════════════════════════════════════════════════════════════════════════════════════════
  const dev = { data: null, query: "", ticked: new Set(), selected: "", edge: "", filter: "", side: "all", fmt: "markdown", lg: null, foundOpen: false };
  const hop = (d) => (d <= 0 ? "" : d === 1 ? "Direct" : `${d} steps`);

  function devModel(m) {
    return {
      layers: m.lanes,
      nodes: m.boxes.map((b) => ({ id: b.id, label: b.technical, sub: `${b.kind}${b.file ? " · " + baseName(b.file) : ""}`, file: b.file, line: b.line,
        layer: b.layer, start: b.start, side: b.side, depth: b.depth, warn: b.unchecked, badge: b.start ? "Searched" : hop(b.depth) })),
      links: m.links.map((l, i) => ({ id: `l${i}`, source: l.source, target: l.target, inferred: l.inferred, kind: l.kinds[0] || "" })),
    };
  }
  const devBox = (id) => dev.data?.map?.boxes.find((b) => b.id === id);
  const devLink = (edgeId) => dev.data?.map?.links[+String(edgeId).slice(1)];

  const LAYER_NOUN = { screen: ["screen", "screens"], client: ["client service", "client services"], api: ["API controller", "API controllers"],
    logic: ["service or data-access class", "services and data-access classes"], sql: ["procedure or view", "procedures and views"], table: ["table", "tables"] };
  function devSummary(m) {
    const i = m.impact, starts = m.boxes.filter((b) => b.start);
    const inferred = m.links.filter((l) => l.inferred).length;
    const layerCount = (id) => m.boxes.filter((b) => b.layer === id).length;
    const upText = LAYERS.filter((l) => i.up_by_layer[l.id]).map((l) => { const n = i.up_by_layer[l.id]; return `${n} ${LAYER_NOUN[l.id][n === 1 ? 0 : 1]}`; }).join(", ");
    const shown = starts.slice(0, 3), more = starts.slice(3);
    return `<section class="dm-summary stack" aria-label="Summary">
      <div class="dm-sum-lead">
        <span class="dm-sum-k">If you change ${starts.length > 1 ? "these" : "this"}</span>
        <h3>${shown.map((b) => `<code>${esc(b.technical)}</code>`).join("")}${more.length ? `<span class="dm-more" title="${esc(more.map((b) => b.technical).join(", "))}">+${more.length} more</span>` : ""}</h3>
        <p>${i.up ? `<b>${plural(i.up, "unit")}</b> above ${starts.length > 1 ? "them" : "it"} could break: ${esc(upText)}.` : `Nothing above ${starts.length > 1 ? "them" : "it"} in the map depends on ${starts.length > 1 ? "them" : "it"}.`} ${starts.length > 1 ? "They rely" : "It relies"} on <b>${plural(i.down, "unit")}</b> below.</p>
        <div class="dm-lanes" aria-label="Jump to a layer">${m.lanes.map((l) => `<button type="button" data-lane="${esc(l.id)}" data-layer="${esc(l.id)}" style="flex:${layerCount(l.id) + m.boxes.length * 0.15}" title="${esc(l.title)}: ${layerCount(l.id)}, show in the map"><i></i><span>${esc(l.title)}</span><b>${layerCount(l.id)}</b></button>`).join("")}</div>
      </div>
      <ul class="dm-kpis">
        <li class="risk-${esc(i.risk)}"><b>${i.risk === "none" ? "None" : esc(RISK_TEXT[i.risk].split(" ")[0])}</b><span>${i.risk === "none" ? "nothing depends on it" : "risk of breaking others"}</span></li>
        <li><b class="t-up">${i.up}</b><span>break if it changes</span></li>
        <li><b class="t-down">${i.down}</b><span>it relies on</span></li>
        <li><b>${m.tests.length}</b><span>${m.tests.length === 1 ? "test covers it" : "tests cover it"}</span></li>
        <li${inferred ? ' class="warn"' : ""}><b>${inferred}</b><span>inferred link${inferred === 1 ? "" : "s"} to confirm</span></li>
      </ul></section>`;
  }

  function devToolbar(m) {
    const n = (s) => m.boxes.filter((b) => s === "all" || b.side === s || b.side === "both" || b.start).length;
    return `<div class="dm-toolbar">
      <label class="dm-filter"><span class="sr-only">Filter units</span><svg viewBox="0 0 24 24" width="15" height="15" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" aria-hidden="true"><circle cx="11" cy="11" r="6.5"/><path d="M20 20l-4.2-4.2"/></svg>
        <input id="dv-filter" type="search" spellcheck="false" placeholder="Filter units" value="${esc(dev.filter)}"></label>
      <div class="seg dm-seg" role="radiogroup" aria-label="Show">
        ${[["all", "Whole chain"], ["up", "Breaks if changed"], ["down", "Relies on"]].map(([k, t]) => `<button type="button" class="seg-btn${dev.side === k ? " active" : ""}" role="radio" aria-checked="${dev.side === k}" data-dvside="${k}">${t} <span class="dm-n">${n(k)}</span></button>`).join("")}
      </div>
      <span class="muted small" id="dv-note" aria-live="polite"></span>
      <span class="dm-legend"><span><i class="k-line"></i>Confirmed</span><span><i class="k-dash"></i>Inferred</span><span><i class="k-up"></i>Breaks if changed</span><span><i class="k-down"></i>Relies on</span></span>
      <button type="button" class="btn ghost sm" id="dv-fit">${ICON.fit} Fit</button>
    </div>`;
  }

  function evidenceList(l) {
    return l.samples.length ? `<ul class="dm-evid">${l.samples.map((s) => `<li><code>${esc(s.from)}</code> <span>${esc(LINK_TEXT[s.kind] || s.kind)}</span> <code>${esc(s.to)}</code>${s.file ? `<button type="button" class="dm-path" data-copy="${esc(loc(s.file, s.line))}" title="Copy path">${esc(baseName(s.file))}${s.line ? ":" + s.line : ""}</button>` : ""}</li>`).join("")}</ul>` : "";
  }
  function confidenceTag(l) {
    return l.inferred ? `<span class="dm-conf inferred" title="The scan matched this by name or URL; confirm it">Inferred · ${Math.round(l.confidence * 100)}%</span>` : `<span class="dm-conf">Confirmed</span>`;
  }

  function devSide() {
    const m = dev.data.map, el = $("#dv-side");
    el.classList.toggle("hidden", !dev.selected && !dev.edge);
    if (dev.edge) {
      const l = devLink(dev.edge), a = devBox(l.source), b = devBox(l.target);
      el.innerHTML = `<div class="dm-side-head"><span class="dm-side-k">Link</span>${confidenceTag(l)}<button type="button" class="dm-close" data-close aria-label="Close details"><svg viewBox="0 0 24 24" width="16" height="16" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" aria-hidden="true"><path d="M6 6l12 12M18 6L6 18"/></svg></button></div>
        <p class="dm-linkline"><code>${esc(a.technical)}</code><span>${esc((l.kinds.map((k) => LINK_TEXT[k] || k)).join(" · ") || "uses")}</span><code>${esc(b.technical)}</code></p>
        ${l.via.length ? `<p class="small muted">Through ${l.via.map((x) => `<code>${esc(x)}</code>`).join(" → ")}, which the map does not draw.</p>` : ""}
        <p class="small muted">${plural(l.count, "code link")} behind it${l.samples.length ? ", for example:" : "."}</p>${evidenceList(l)}
        ${l.inferred ? `<p class="dm-callout">Part of this link rests on a name or URL match, not a proven reference. Confirm it before relying on it.</p>` : ""}`;
      return;
    }
    const b = devBox(dev.selected);
    if (!b) { el.innerHTML = ""; return; }
    const L = m.links.map((l, i) => ({ ...l, i }));
    const rel = (list, other) => list.map((l) => { const x = devBox(l[other]); return x ? `<li><button type="button" class="dm-rel" data-goto="${esc(x.id)}" data-layer="${esc(x.layer)}"><i></i>${esc(x.technical)}</button><button type="button" class="dm-rel-ev${l.inferred ? " inferred" : ""}" data-edge="l${l.i}" title="Show the evidence">${l.inferred ? "inferred" : "evidence"}</button></li>` : ""; }).join("");
    const inn = L.filter((l) => l.target === b.id), out = L.filter((l) => l.source === b.id);
    const ch = dev.lg ? dev.lg.chain(b.id) : { up: [], down: [] };
    const tests = m.tests.filter((t) => t.covers.includes(b.id));
    el.innerHTML = `<div class="dm-side-head"><span class="dm-side-k" data-layer="${esc(b.layer)}"><i></i>${esc(LAYER_BY_ID[b.layer]?.title || b.layer)}</span><span class="muted small dm-side-sub">${esc(b.kind)}${b.start ? " · searched" : b.depth ? " · " + hop(b.depth) : ""}</span><button type="button" class="dm-close" data-close aria-label="Close details"><svg viewBox="0 0 24 24" width="16" height="16" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" aria-hidden="true"><path d="M6 6l12 12M18 6L6 18"/></svg></button></div>
      <h3 class="dm-side-title">${esc(b.technical)}</h3>
      ${b.file ? `<div class="dm-where"><code>${esc(loc(b.file, b.line))}</code><button type="button" class="dm-copy" data-copy="${esc(loc(b.file, b.line))}">${ICON.copy}<span>Copy path</span></button></div>` : ""}
      <div class="dm-chainnums"><span><b class="t-up">${ch.up.length}</b> break if it changes</span><span><b class="t-down">${ch.down.length}</b> it relies on</span></div>
      ${inn.length ? `<div class="dm-relgroup"><span class="dm-rel-l">Used by</span><ul>${rel(inn, "source")}</ul></div>` : ""}
      ${out.length ? `<div class="dm-relgroup"><span class="dm-rel-l">Uses</span><ul>${rel(out, "target")}</ul></div>` : ""}
      ${b.parts.length ? `<div class="dm-relgroup"><span class="dm-rel-l">Parts involved</span><p class="small">${b.parts.map((p) => `<code>${esc(p)}</code>`).join(" ")}${b.parts_more ? ` <span class="muted">and ${b.parts_more} more</span>` : ""}</p></div>` : ""}
      ${tests.length ? `<div class="dm-relgroup"><span class="dm-rel-l">Tests</span><p class="small">${tests.map((t) => `<code>${esc(t.name)}</code>`).join(" ")}</p></div>` : ""}
      ${b.unchecked ? `<p class="dm-callout">${plural(b.unchecked, "link")} from this unit could not be traced (an endpoint or table the code does not define).</p>` : ""}
      <label class="dm-incl"><input type="checkbox" data-tick="${esc(b.id)}" ${dev.ticked.has(b.id) ? "checked" : ""}> Include in the merge checklist</label>
      <div class="dm-side-actions">${b.start ? "" : `<button type="button" class="btn ghost sm" data-recenter="${esc(b.id)}">${ICON.target} Map from here</button>`}<button type="button" class="btn ghost sm" data-codegraph="${esc(b.id)}">Code graph ${ICON.out}</button></div>`;
  }

  function devTests(m) {
    const t = m.tests;
    return `<div class="dm-tests"><span class="dm-rel-l">${ICON.flask} Tests to run</span>${t.length
      ? `<ul>${t.map((x) => `<li><code>${esc(x.name)}</code><button type="button" class="dm-path" data-copy="${esc(loc(x.file, x.line))}">${esc(baseName(x.file))}</button></li>`).join("")}</ul>`
      : `<p class="small muted">No automated test uses these units${m.tests_total ? ` (${plural(m.tests_total, "test class", "test classes")} in the code base)` : ""}. Test the screens above the change by hand.</p>`}</div>`;
  }

  function devExportText(fmt) {
    const m = dev.data?.map; if (!m) return "";
    const chosen = m.boxes.filter((b) => dev.ticked.has(b.id)), md = fmt === "markdown", branch = dev.data.branch || "develop";
    if (fmt === "csv") {
      const q = (v) => `"${String(v ?? "").replace(/"/g, '""')}"`;
      return ["Layer,Unit,Kind,File,Line,Position,Untraced links",
        ...LAYERS.flatMap((l) => chosen.filter((b) => b.layer === l.id).map((b) => [l.title, b.technical, b.kind, b.file || "", b.line || "", b.start ? "Searched" : b.side === "up" ? "Breaks if changed" : b.side === "both" ? "Both" : "Relied on", b.unchecked].map(q).join(",")))].join("\n");
    }
    const starts = m.boxes.filter((b) => b.start).map((b) => b.technical).join(", ");
    const out = md ? [`**Merge checklist: ${dev.query}** · dependency graph of ${branch}, ${today()}`, "", `Changing: ${starts}. ${RISK_TEXT[m.impact.risk]}: ${plural(m.impact.up, "unit")} above could break.`, "", "Before merging, confirm each of these still works:"]
      : [`Merge checklist: ${dev.query} (dependency graph of ${branch}, ${today()})`, `Changing: ${starts}. ${RISK_TEXT[m.impact.risk]}: ${plural(m.impact.up, "unit")} above could break.`, "Before merging, confirm each of these still works:"];
    for (const l of LAYERS) {
      const items = chosen.filter((b) => b.layer === l.id);
      if (!items.length) continue;
      out.push("", md ? `### ${l.title}` : `${l.title}:`);
      items.forEach((b) => out.push(md ? `- [ ] **${b.technical}** (${b.kind.toLowerCase()}${b.file ? `, \`${loc(b.file, b.line)}\`` : ""})${b.side === "up" ? " — breaks if changed" : ""}` : `- [ ] ${b.technical} (${b.kind.toLowerCase()}${b.file ? `, ${loc(b.file, b.line)}` : ""})${b.side === "up" ? " - breaks if changed" : ""}`));
    }
    const inSet = new Set(chosen.map((b) => b.id));
    const inferred = m.links.filter((l) => l.inferred && inSet.has(l.source) && inSet.has(l.target));
    if (inferred.length) {
      out.push("", md ? "### Links to confirm (inferred)" : "Links to confirm (inferred):");
      inferred.forEach((l) => out.push(`- ${devBox(l.source).technical} → ${devBox(l.target).technical}`));
    }
    const tests = m.tests.filter((t) => t.covers.some((c) => inSet.has(c)));
    out.push("", md ? "### Tests to run" : "Tests to run:");
    if (tests.length) tests.forEach((t) => out.push(`- ${t.name} (${t.file})`)); else out.push("- No automated test covers these units. Test the affected screens by hand.");
    const untraced = chosen.reduce((n, b) => n + b.unchecked, 0);
    out.push("");
    if (m.shared?.length) out.push(`Used across the whole app, not drawn: ${m.shared.join(", ")}.`);
    if (untraced) out.push(`Not fully checked: ${plural(untraced, "link")} from these units could not be traced.`);
    out.push(md ? "_A starting point from the code, not a guarantee._" : "A starting point from the code, not a guarantee.");
    return out.join("\n");
  }

  function devChecklist(m) {
    const rows = LAYERS.map((l) => {
      const items = m.boxes.filter((b) => b.layer === l.id); if (!items.length) return "";
      return `<div class="dm-cl-group" data-layer="${esc(l.id)}"><div class="dm-cl-h"><i></i>${esc(l.title)}<span>${items.length}</span></div>
        ${items.map((b) => `<div class="dm-cl-row${dev.selected === b.id ? " sel" : ""}" data-row="${esc(b.id)}"><input type="checkbox" data-tick="${esc(b.id)}" ${dev.ticked.has(b.id) ? "checked" : ""} aria-label="Include ${esc(b.technical)}">
          <button type="button" class="dm-cl-name" data-goto="${esc(b.id)}">${esc(b.technical)}</button>
          <span class="dm-cl-side s-${esc(b.side)}">${b.start ? "searched" : b.side === "up" ? "breaks" : b.side === "both" ? "both" : "relied on"}</span>
          <span class="dm-cl-file" title="${esc(loc(b.file, b.line))}">${esc(baseName(b.file))}</span></div>`).join("")}</div>`;
    }).join("");
    return `<section class="dm-check" aria-labelledby="dv-check-h">
      <div class="dm-check-list"><header><h3 id="dv-check-h">Check before you merge</h3><span class="muted small" id="dv-count"></span>
        <span class="dm-check-tools"><button type="button" class="btn ghost sm" id="dv-all">Tick all</button><button type="button" class="btn ghost sm" id="dv-none">Clear</button></span></header>
        <div class="dm-prog" aria-hidden="true"><i id="dv-prog"></i></div><div class="dm-cl">${rows}</div>${devTests(m)}</div>
      <div class="dm-export"><header><h3>Checklist</h3><div class="seg dm-seg" role="tablist" aria-label="Format">${[["text", "Plain"], ["markdown", "Markdown"], ["csv", "CSV"]].map(([k, t]) => `<button type="button" class="seg-btn" role="tab" data-dvfmt="${k}">${t}</button>`).join("")}</div></header>
        <textarea id="dv-text" class="dm-text" rows="14" aria-label="Merge checklist text" spellcheck="false"></textarea>
        <div class="dm-export-actions"><button class="btn primary" id="dv-copy" type="button">${ICON.copy} Copy checklist</button><button class="btn ghost" id="dv-download" type="button">Download</button></div></div>
    </section>`;
  }

  function devRefreshExport() {
    const m = dev.data.map, n = m.boxes.filter((b) => dev.ticked.has(b.id)).length;
    $("#dv-text").value = devExportText(dev.fmt);
    $("#dv-count").textContent = `${n} of ${m.boxes.length} ticked`;
    $("#dv-prog").style.width = `${m.boxes.length ? (n / m.boxes.length) * 100 : 0}%`;
    $$("[data-dvfmt]").forEach((x) => { const on = x.dataset.dvfmt === dev.fmt; x.classList.toggle("active", on); x.setAttribute("aria-selected", String(on)); });
    $("#dv-copy").disabled = $("#dv-download").disabled = !n;
    $$("[data-tick]").forEach((c) => { c.checked = dev.ticked.has(c.dataset.tick); });
  }

  function devApplyFade() {
    const m = dev.data?.map; if (!m || !dev.lg) return;
    const q = dev.filter.trim().toLowerCase();
    const side = (b) => dev.side === "all" || b.start || b.side === dev.side || b.side === "both";
    const ok = dev.lg.fade((n) => { const b = devBox(n.id); return side(b) && (!q || `${b.technical} ${b.kind} ${b.file}`.toLowerCase().includes(q)); });
    $("#dv-note").textContent = q || dev.side !== "all" ? `${ok} of ${m.boxes.length} shown` : "";
  }

  function devSelect(id, edge = "") {
    dev.selected = edge ? "" : (dev.selected === id ? "" : id); dev.edge = edge;
    dev.lg?.select(dev.selected, dev.edge);
    $$(".dm-cl-row").forEach((r) => r.classList.toggle("sel", r.dataset.row === dev.selected));
    devSide();
  }

  function renderDev(d) {
    dev.data = d; dev.selected = ""; dev.edge = ""; dev.filter = ""; dev.side = "all";
    foundBox(d, dev.query, true);
    const out = $("#map-out");
    if (!d.map) {
      out.innerHTML = resultBar(dev.query) + emptyState(ICON.search, `Nothing found for “${esc(dev.query)}”`, "Try a screen, controller, service, procedure or table name.", `<div class="dm-chips">${chips("Try", examples, "data-q")}</div>`);
      return;
    }
    const m = d.map;
    dev.ticked = new Set(m.boxes.map((b) => b.id));
    const risk = m.impact.risk;
    out.innerHTML = `${resultBar(dev.query, { pill: riskPill(risk, risk === "none" ? "Nothing depends on it" : `${RISK_TEXT[risk]} · ${plural(m.impact.up, "unit")} above`),
        actions: `<button type="button" class="btn ghost sm" data-codegraph="">Open in Code graph ${ICON.out}</button>` })}
      ${devSummary(m)}
      <section class="dm-canvas-card dm-wide">${devToolbar(m)}
        <div class="dm-stage"><div id="dv-cy" class="dm-canvas" role="application" aria-label="Dependency chain by layer. Use the checklist below to move through the units with the keyboard."></div>
          <aside class="dm-side dm-dock hidden" id="dv-side" aria-live="polite"></aside>
          <p class="dm-hint">Select a unit to trace its chain · select a link for its evidence · double-click to map from a unit</p></div>
      </section>
      ${devChecklist(m)}
      <div class="dm-foot">
        ${m.truncated ? `<p>Only the closest ${m.boxes.length} units are drawn${Object.values(m.more || {}).reduce((a, c) => a + c, 0) ? `; ${Object.values(m.more).reduce((a, c) => a + c, 0)} more are connected` : ""}. Search something more specific to focus.</p>` : ""}
        ${m.shared?.length ? `<p>Used across the whole app, so not drawn: ${m.shared.map(esc).join(", ")}.</p>` : ""}
        ${m.unchecked ? `<p>${plural(m.unchecked, "link")} from these units could not be traced (a call to an endpoint that is not in the code, or a table the code does not define). Treat the map as a starting point.</p>` : ""}
      </div>`;
    const host = $("#dv-cy");
    host.style.height = `${Math.max(460, Math.min(Math.round(window.innerHeight * 0.72), 220 + m.boxes.length * 9))}px`;
    dev.lg = laneGraph(host, devModel(m));
    if (dev.lg) {
      dev.lg.cy.on("tap", "node", (ev) => { if (!ev.target.hasClass("anchor")) devSelect(ev.target.id()); });
      dev.lg.cy.on("dbltap", "node", (ev) => { const b = devBox(ev.target.id()); if (b && !b.start) recenter(b); });
      dev.lg.cy.on("tap", "edge", (ev) => devSelect("", ev.target.id()));
      dev.lg.cy.on("tap", (ev) => { if (ev.target === dev.lg.cy && (dev.selected || dev.edge)) devSelect(""); });
    }
    devSide();
    devRefreshExport();
  }

  function recenter(b) {
    dev.query = b.technical; $("#map-q").value = b.technical;
    runDev(null, b.id);
  }

  async function runDev(ev, ids = "") {
    if (ev) ev.preventDefault();
    const q = ids ? dev.query || $("#map-q").value.trim() : $("#map-q").value.trim();
    if (!q && !ids) { $("#map-q").focus(); return; }
    dev.query = q;
    remember(q); paintSuggest(); crumbs(q);
    $("#map-go").disabled = true;
    $("#map-out").innerHTML = resultBar(q) + skeleton("Building the map");
    try {
      renderDev(await api(`/api/feature?q=${encodeURIComponent(q)}&dir=both&depth=5&mode=developer${ids ? "&ids=" + encodeURIComponent(ids) : ""}`));
      reveal($("#map-out"));
    } catch (e) { $("#map-out").innerHTML = resultBar(q) + `<p class="error">${esc(e.message)}</p>`; }
    finally { $("#map-go").disabled = false; }
  }

  function wireDev() {
    const out = $("#map-out");
    out.addEventListener("input", (ev) => { if (ev.target.id === "dv-filter") { dev.filter = ev.target.value; devApplyFade(); } });
    out.addEventListener("click", async (ev) => {
      if (mapMode() !== "developer" || !dev.data?.map) return;
      const t = ev.target;
      const cp = t.closest("[data-copy]");
      if (cp) { await copyText(cp.dataset.copy, `Copied ${cp.dataset.copy}`); return; }
      const sd = t.closest("[data-dvside]");
      if (sd) { dev.side = sd.dataset.dvside; $$("[data-dvside]").forEach((b) => { const on = b === sd; b.classList.toggle("active", on); b.setAttribute("aria-checked", String(on)); }); devApplyFade(); return; }
      if (t.closest("#dv-fit")) { dev.lg?.fit(); return; }
      if (t.closest("[data-close]")) { devSelect(""); return; }
      const ln = t.closest("[data-lane]");
      if (ln) { dev.lg?.panToLane(ln.dataset.lane); $("#dv-cy").scrollIntoView({ block: "nearest", behavior: reduceMotion() ? "auto" : "smooth" }); return; }
      const cg = t.closest("[data-codegraph]");
      if (cg) { const b = devBox(cg.dataset.codegraph || dev.selected); openInCodeGraph(b ? b.technical : dev.query, b ? b.id : ""); return; }
      const rc = t.closest("[data-recenter]");
      if (rc) { recenter(devBox(rc.dataset.recenter)); return; }
      const eg = t.closest("[data-edge]");
      if (eg) { devSelect("", eg.dataset.edge); return; }
      const go = t.closest("[data-goto]");
      if (go) { devSelect(go.dataset.goto === dev.selected ? "" : go.dataset.goto); if (dev.selected) dev.lg?.focus(dev.selected); return; }
      if (t.matches("[data-tick]")) { t.checked ? dev.ticked.add(t.dataset.tick) : dev.ticked.delete(t.dataset.tick); devRefreshExport(); return; }
      if (t.closest("#dv-all")) { dev.data.map.boxes.forEach((b) => dev.ticked.add(b.id)); devRefreshExport(); return; }
      if (t.closest("#dv-none")) { dev.ticked.clear(); devRefreshExport(); return; }
      const f = t.closest("[data-dvfmt]");
      if (f) { dev.fmt = f.dataset.dvfmt; devRefreshExport(); return; }
      if (t.closest("#dv-copy")) { await copyText($("#dv-text").value, "Copied. Paste it into your pull request."); return; }
      if (t.closest("#dv-download")) { download($("#dv-text").value, `merge-checklist-${slug(dev.query)}.${{ text: "txt", markdown: "md", csv: "csv" }[dev.fmt]}`); return; }
    });
  }

  // ═════════════════════════════════════════════════════════════════════════════════════════════════════════════════
  // Product team: whole features, no layers
  // ═════════════════════════════════════════════════════════════════════════════════════════════════════════════════
  const imp = { workflow: "", fallback: false, data: null, assess: null, query: "", desc: "", ticked: new Set(), selected: "", cy: null, fmt: "text", risk: "all", busy: 0 };
  // Plain words for a product reader (the wording reviewed on the old page).
  const IMP_REL = { direct: "Uses it", shared: "Shares data with it", indirect: "Affected through another feature", relied: "You rely on it", data: "Uses the same data", mutual: "Two-way link" };
  const IMP_REL_SHORT = { direct: "Uses it", shared: "Shares data", indirect: "Through another", relied: "You rely on it", data: "Same data", mutual: "Two-way" };
  const IMP_RISK = { high: "Likely affected", medium: "Worth checking", low: "Probably fine", none: "Not expected to change" };
  // Before the AI has read a described change nothing is known to be affected, so the labels only say how close the link is.
  const IMP_LINK = { high: "Closely connected", medium: "Connected", low: "Loosely connected" };
  const IMP_FILTER = { high: "Likely", medium: "Check", low: "Probably fine", none: "Not affected" };
  const IMP_FILTER_PRE = { high: "Close", medium: "Connected", low: "Loose" };
  const IMP_ORDER = { high: 0, medium: 1, low: 2, none: 3 };
  const REL_ORDER = ["mutual", "direct", "shared", "indirect", "data", "relied"];

  const impFeatures = () => imp.data?.impact?.features || [];
  const impName = (id) => [...imp.data.impact.starts, ...imp.data.impact.foundations, ...(imp.data.impact.items || []), ...impFeatures()].find((x) => x.id === id)?.label || "";
  const impAssessed = () => !!imp.assess?.ai;
  const impA = (id) => imp.assess?.byId?.[id];
  const impRisk = (f) => (impAssessed() ? (impA(f.id)?.risk || "none") : f.level);
  const impBadge = (f) => (impAssessed() ? IMP_RISK[impRisk(f)] : IMP_LINK[impRisk(f)]);
  // Only the AI's specific check is shown; a generic "confirm it still works" line repeated on every card is just noise.
  const impCheck = (f) => impA(f.id)?.check || "";
  function impWhy(f) {
    const a = impA(f.id)?.why;
    if (a) return a;
    // the relation chip already says how they are connected; the sentence says what that means for a change
    return { direct: "A change to your feature can break it.", indirect: `Uses ${impName(f.via_feature) || "a connected feature"}, which uses your feature.`,
      relied: "A change to it can break your feature.",
      mutual: "A change on either side can affect the other.",
      data: "Reads or writes the same data, for example in a report, import or integration." }[f.relation] || "A change to the shared data can affect both.";
  }
  const impSorted = () => [...impFeatures()].sort((a, b) => IMP_ORDER[impRisk(a)] - IMP_ORDER[impRisk(b)] || b.score - a.score || a.label.localeCompare(b.label));
  const impPickDefault = () => { imp.ticked = new Set(impFeatures().filter((f) => ["high", "medium"].includes(impRisk(f))).map((f) => f.id)); };

  function impSummary(d) {
    const f = d.features, n = (r) => f.filter((x) => x.relation === r).length;
    const parts = [["mutual", "have a two-way link"], ["direct", "use it"], ["shared", "share data with it"], ["indirect", "are affected through another feature"], ["data", "use the same data"], ["relied", "you rely on"]].filter(([r]) => n(r));
    return `<section class="dm-summary product" aria-label="Summary">
      <div class="dm-sum-lead"><span class="dm-sum-k">If you change</span><h3>${esc(d.starts.map((s) => s.label).join(" + "))}</h3>
        <p>${f.length ? `<b>${plural(f.length, "other feature")}</b> ${f.length === 1 ? "is" : "are"} connected to it.` : "Nothing outside it uses what it is built on, so it looks self-contained."}</p>
        ${f.length ? `<div class="dm-strip" role="img" aria-label="${parts.map(([r]) => `${n(r)} ${IMP_REL_SHORT[r]}`).join(", ")}">${parts.map(([r]) => `<i class="rel-${r}" style="flex:${n(r)}" title="${IMP_REL_SHORT[r]}: ${n(r)}"></i>`).join("")}</div>` : ""}</div>
      ${f.length ? `<ul class="dm-kpis">${parts.map(([r, t]) => `<li><b class="rel-t-${r}">${n(r)}</b><span>${t}</span></li>`).join("")}</ul>` : ""}</section>`;
  }

  function impVerdict() {
    if (!imp.desc) return "";
    const n = impFeatures().length;
    if (imp.busy) return `<section class="dm-verdict v-pending" role="status"><span class="dm-spin" aria-hidden="true"></span><div><h3>Checking whether this change reaches other features…</h3><p>Reading ${pl(n, "connected feature")} against your description.</p></div></section>`;
    const a = imp.assess;
    if (!a) return "";
    if (!a.ai) return `<section class="dm-verdict v-pending" role="status"><div><h3>${pl(n, "feature")} connected</h3><p>${esc(a.note || "The AI check did not run, so these are ranked by how tightly each is connected.")}</p></div></section>`;
    return `<section class="dm-verdict v-${esc(a.verdict)}" role="status"><span class="dm-verdict-ico">${ICON[a.verdict] || ""}</span><div><h3>${esc(a.headline)}</h3>${a.summary ? `<p>${esc(a.summary)}</p>` : ""}</div></section>`;
  }

  function impAssessCard() {
    const a = imp.assess, head = (ai) => `<div class="dm-side-head"><span class="dm-side-k">Your change</span>${ai ? `<span class="dm-ai">AI</span>` : ""}</div>`;
    if (imp.busy) return `${head(true)}<p class="small muted">Reading the connections against your description…</p><div class="dm-lines" aria-hidden="true"><i></i><i></i><i style="width:70%"></i></div>`;
    if (!imp.desc) return "";   // the form above is the one place to describe a change
    if (!a) return `${head(false)}<p class="small muted">The check did not finish.</p><button type="button" class="btn ghost sm" id="imp-retry">Try again</button>`;
    return `${head(a.ai)}<blockquote class="dm-quote">${esc(imp.desc)}</blockquote>
      ${a.inside?.length ? `<div class="dm-relgroup"><span class="dm-rel-l">Inside your feature</span><ul class="dm-plain">${a.inside.map((x) => `<li><b>${esc(x.name)}</b>${x.why ? `<span>${esc(x.why)}</span>` : ""}${x.check ? `<span class="dm-check-line"><em>Check</em>${esc(x.check)}</span>` : ""}</li>`).join("")}</ul></div>` : ""}
      ${a.questions?.length ? `<div class="dm-relgroup"><span class="dm-rel-l">Settle before building</span><ul class="dm-plain">${a.questions.map((q) => `<li>${esc(q)}</li>`).join("")}</ul></div>` : ""}
      <p class="small muted">${a.note ? esc(a.note) : "Written by AI from feature names only. Please confirm with engineering."}</p>`;
  }

  function impDetail() {
    const d = imp.data.impact, f = impFeatures().find((x) => x.id === imp.selected), s = d.starts.find((x) => x.id === imp.selected), x = f || s;
    if (!x) return "";          // shown once a feature is picked on the diagram or in the list
    const via = (f?.via || []).map(impName).filter(Boolean);
    return `<div class="dm-side-head"><span class="dm-side-k">Selected</span>${f ? `<span class="dm-badge b-${impRisk(f)}">${esc(impBadge(f))}</span>` : `<span class="dm-badge b-start">Your feature</span>`}</div>
      <h3 class="dm-side-title">${esc(x.label)}</h3>${x.summary ? `<p class="small muted">${esc(x.summary)}</p>` : ""}
      ${f ? `<p class="dm-relname rel-t-${f.relation}"><i class="rel-${f.relation}"></i>${IMP_REL[f.relation]}</p><p class="small">${esc(impWhy(f))}</p>
        ${via.length ? `<div class="dm-relgroup"><span class="dm-rel-l">What they share</span><p class="dm-tags">${via.map((v) => `<span>${esc(v)}</span>`).join("")}</p></div>` : ""}
        <button type="button" class="btn ghost sm" data-refocus="${esc(x.id)}">See what depends on this feature</button>` : `<p class="small muted">The feature you are changing.</p>`}
      ${imp.data.workflow ? "" : `<form class="dm-rename imp-rename" data-id="${esc(x.id)}"><label class="small muted" for="imp-rn">${x.named_by === "edited" ? "Renamed by your team" : x.named_by === "ai" ? "Name suggested by AI" : "Name"}</label>
        <div class="dm-rename-row"><input id="imp-rn" value="${esc(x.label)}" maxlength="60" spellcheck="false"><button class="btn ghost sm" type="submit">Save name</button></div></form>`}`;
  }

  function impBuiltOn(d) {
    if (!d.foundations.length && !d.shared.length) return "";
    const tags = d.foundations.length ? `<p class="dm-tags">${d.foundations.map((x) => `<span>${esc(x.label)}</span>`).join("")}</p>` : "";
    if (d.workflow) return `<section class="dm-block"><div class="dm-side-head"><span class="dm-side-k">What it holds</span></div><p class="small muted">The main information this feature keeps. Features that use it depend on it.</p>${tags}</section>`;
    return `<section class="dm-block"><div class="dm-side-head"><span class="dm-side-k">What it is built on</span></div><p class="small muted">Features that share these are connected to yours. Changing them can reach all of them.</p>${tags}
      ${d.shared.length ? `<p class="small muted">Used across the whole product, so not counted: ${d.shared.map(esc).join(", ")}.</p>` : ""}</section>`;
  }

  function impCard(f) {
    const r = impRisk(f), via = f.via.map(impName).filter(Boolean);
    const tags = via.slice(0, 3).map((v) => `<span>${esc(v)}</span>`).join("") + (via.length > 3 ? `<span class="more" title="${esc(via.slice(3).join(", "))}">+${via.length - 3}</span>` : "");
    return `<article class="dm-fcard risk-${r}${imp.selected === f.id ? " sel" : ""}" data-id="${esc(f.id)}" tabindex="0" aria-label="${esc(f.label)}, ${esc(impBadge(f))}, ${esc(IMP_REL[f.relation])}">
      <div class="dm-fcard-head">
        <label class="dm-tick" title="Include in the PBI notes"><input type="checkbox" data-itick="${esc(f.id)}" ${imp.ticked.has(f.id) ? "checked" : ""} aria-label="Include ${esc(f.label)}"></label>
        <h4>${esc(f.label)}</h4><span class="dm-badge b-${r}">${esc(impBadge(f))}</span></div>
      <div class="dm-fcard-body">
        <span class="dm-relchip"><i class="rel-${f.relation}"></i>${IMP_REL[f.relation]}</span>
        <p class="dm-why">${esc(impWhy(f))}</p>
        ${r === "none" || !impCheck(f) ? "" : `<p class="dm-check-line"><em>Check</em>${esc(impCheck(f))}</p>`}</div>
      ${via.length ? `<div class="dm-fcard-foot"><span class="dm-foot-l">What they share</span><span class="dm-ftags">${tags}</span></div>` : ""}</article>`;
  }

  function impList() {
    const all = impSorted(), show = all.filter((f) => imp.risk === "all" || impRisk(f) === imp.risk);
    const counts = ["high", "medium", "low", "none"].map((k) => [k, all.filter((f) => impRisk(f) === k).length]).filter(([, c]) => c);
    const names = impAssessed() ? IMP_FILTER : IMP_FILTER_PRE;
    const filters = counts.length > 1 ? `<div class="seg dm-seg" role="radiogroup" aria-label="Filter by risk">${[["all", `All ${all.length}`], ...counts.map(([k, c]) => [k, `${names[k]} ${c}`])].map(([k, t]) => `<button type="button" class="seg-btn${imp.risk === k ? " active" : ""}" role="radio" aria-checked="${imp.risk === k}" data-irisk="${k}">${t}</button>`).join("")}</div>` : "";
    const nudge = !imp.desc && all.length ? `<p class="dm-nudge">Ranked by how closely each is connected. <button type="button" class="dm-linkbtn" id="imp-describe">Describe your change</button> to see which ones it would really affect.</p>` : "";
    return `<section class="dm-list"><header><h3>Features to review <span class="dm-n">${all.length}</span></h3>${filters}</header>${nudge}
      <div class="dm-fcards">${show.map(impCard).join("") || `<p class="dm-none">${all.length ? "Nothing at this level." : "No other features depend on this one, so changing it should not affect other features. Ask engineering to confirm if the change touches shared data."}</p>`}</div></section>`;
  }

  function impExportText(fmt) {
    const d = imp.data?.impact; if (!d) return "";
    const md = fmt === "markdown", start = d.starts.map((s) => s.label).join(" + "), list = impSorted().filter((f) => imp.ticked.has(f.id));
    const b = (t) => (md ? `**${t}**` : t), h = (t) => (md ? `### ${t}` : `${t}:`);
    const out = [md ? `**Impact check: ${start}** · dependency graph of ${imp.data.branch || "develop"}, ${today()}` : `Impact check: ${start} (dependency graph of ${imp.data.branch || "develop"}, ${today()})`];
    if (imp.desc) out.push("", `${b("Planned change")}: ${imp.desc}`);
    if (imp.assess?.headline) out.push("", `${b("Does it affect other features?")} ${imp.assess.headline}`);
    if (imp.assess?.summary) out.push("", imp.assess.summary);
    out.push("", h("Features to review"));
    if (!list.length) out.push("- None selected.");
    list.forEach((f) => { const r = impRisk(f); out.push(`- ${b(f.label)} (${impAssessed() ? IMP_RISK[r] : IMP_LINK[r]}, ${IMP_REL[f.relation].toLowerCase()}): ${impWhy(f)}${r === "none" || !impCheck(f) ? "" : ` Check: ${impCheck(f)}`}`); });
    if (imp.assess?.inside?.length) { out.push("", h("Inside the feature")); imp.assess.inside.forEach((x) => out.push(`- ${b(x.name)}: ${x.why}${x.check ? ` Check: ${x.check}` : ""}`)); }
    if (imp.assess?.questions?.length) { out.push("", h("To settle before building")); imp.assess.questions.forEach((q) => out.push(`- ${q}`)); }
    if (d.foundations.length) out.push("", `${b("Built on")}: ${d.foundations.map((x) => x.label).join(", ")}.`);
    if (d.unchecked) out.push(`Not fully checked: ${plural(d.unchecked, "link")} could not be traced. Ask a developer to confirm.`);
    out.push("", md ? "_A starting point from the code, not a guarantee._" : "A starting point from the code, not a guarantee.");
    return out.join("\n");
  }

  function impExportCard() {
    return `<section class="dm-export dm-export-wide"><header><h3>For your PBI description</h3><span class="muted small" id="imp-count"></span>
        <div class="seg dm-seg" role="tablist" aria-label="Format"><button type="button" class="seg-btn" role="tab" data-ifmt="text">Plain</button><button type="button" class="seg-btn" role="tab" data-ifmt="markdown">Markdown</button></div></header>
      <div class="dm-prog" aria-hidden="true"><i id="imp-prog"></i></div>
      <textarea id="imp-text" class="dm-text" rows="10" aria-label="Impact notes"></textarea>
      <div class="dm-export-actions"><button class="btn primary" id="imp-copy" type="button">${ICON.copy} Copy for PBI</button><button class="btn ghost" id="imp-download" type="button">Download</button></div></section>`;
  }

  function impCountTicks() {
    const n = impFeatures().filter((f) => imp.ticked.has(f.id)).length, tot = impFeatures().length;
    $("#imp-text").value = impExportText(imp.fmt);
    $("#imp-count").textContent = `${n} of ${tot} included`;
    $("#imp-prog").style.width = `${tot ? (n / tot) * 100 : 0}%`;
    $("#imp-copy").disabled = $("#imp-download").disabled = !n;
  }

  function impRefresh() {
    if (!imp.data?.impact || !$("#imp-list")) return;
    $("#imp-verdict").innerHTML = impVerdict();
    $("#imp-assess").innerHTML = impAssessCard();
    $("#imp-detail").innerHTML = impDetail();
    $("#imp-list").innerHTML = impList();
    $$("[data-ifmt]").forEach((x) => { const on = x.dataset.ifmt === imp.fmt; x.classList.toggle("active", on); x.setAttribute("aria-selected", String(on)); });
    impCountTicks();
    impStyleGraph();
  }

  // graph: features that depend on yours on the left, yours in the middle, what yours relies on to the right
  function impElements(d) {
    const first = d.starts[0].id, wrap = (t) => (t.length > 32 ? t.slice(0, 30) + "…" : t), DX = 300, DY = 70;
    const col = (f) => (f.relation === "indirect" ? -2 : f.relation === "relied" ? 1 : -1);
    const cols = { [-2]: [], [-1]: [], 0: [...d.starts], 1: [] };
    d.features.forEach((f) => cols[col(f)].push(f));
    Object.values(cols).forEach((list) => list.sort((a, b) => REL_ORDER.indexOf(a.relation) - REL_ORDER.indexOf(b.relation) || a.label.localeCompare(b.label)));
    const rows = Math.max(...Object.values(cols).map((c) => c.length), 1), top = -((rows - 1) * DY) / 2 - 64;
    const head = { [-2]: "Depend on those", [-1]: "Depend on your feature", 0: "Your feature", 1: "Your feature relies on" };
    const nodes = [];
    Object.entries(cols).forEach(([c, list]) => {
      if (!list.length) return;
      nodes.push({ data: { id: `h:${c}`, label: head[c].toUpperCase(), hdr: 1 }, position: { x: c * DX, y: top }, selectable: false, grabbable: false });
      const gap = c == 0 ? 92 : DY;
      list.forEach((f, i) => nodes.push({ data: { id: f.id, label: wrap(f.label), full: f.label, ...(c == 0 ? { start: 1 } : { rel: f.relation }) }, position: { x: c * DX, y: (i - (list.length - 1) / 2) * gap } }));
    });
    const edges = d.features.map((f) => {
      const ends = f.relation === "relied" ? [first, f.id] : f.relation === "indirect" && f.via_feature ? [f.id, f.via_feature] : [f.id, first];
      return { data: { id: `${ends[0]}>${ends[1]}`, source: ends[0], target: ends[1], rel: f.relation, w: 1.6 + Math.min(3, f.score * 0.5) } };
    });
    return { elements: [...nodes, ...edges], rows };
  }

  function pillStyle(v) {
    return { shape: "round-rectangle", width: (ele) => textWidth(ele.data("label"), ele.data("start") ? 14 : ele.data("hdr") ? 11 : 13, 700) + 6, height: 30, padding: 10, "corner-radius": 11, "background-color": v("--surface"), "border-width": 1.5, "border-color": v("--border-strong"),
      label: fx("label", ""), "text-valign": "center", "text-halign": "center", "font-family": v("--sans"), "font-size": 13, "font-weight": 600, color: v("--text"),
      "underlay-color": fx("halo", v("--brand")), "underlay-opacity": 0, "underlay-padding": 7, "underlay-shape": "round-rectangle", "transition-property": "opacity, underlay-opacity", "transition-duration": "180ms", "overlay-opacity": 0 };
  }

  function impStyle(v) {
    const rel = (r) => v(`--rel-${r}`);
    return [
      { selector: "node", style: pillStyle(v) },
      ...REL_ORDER.map((r) => ({ selector: `node[rel = "${r}"]`, style: { "border-color": rel(r), "border-width": 2 } })),
      { selector: "node[hdr]", style: { "background-opacity": 0, "border-width": 0, padding: 0, height: 20, "font-size": 11, "font-weight": 700, color: v("--text-3"), events: "no" } },
      { selector: "node[start]", style: { height: 36, padding: 13, "background-color": v("--brand"), "border-color": v("--brand-3"), color: v("--brand-ink"), "font-size": 14, "font-weight": 700, "underlay-color": v("--brand"), "underlay-opacity": 0.25, "underlay-padding": 10 } },
      { selector: "node[halo]", style: { "underlay-opacity": 0.32 } },
      { selector: "node.none", style: { opacity: 0.4 } },
      { selector: "edge", style: { width: fx("w", 1.6), opacity: 0.6, "curve-style": "bezier", "line-color": v("--border-strong"), "target-arrow-shape": "triangle", "target-arrow-color": v("--border-strong"), "arrow-scale": 0.9, "overlay-opacity": 0 } },
      ...REL_ORDER.map((r) => ({ selector: `edge[rel = "${r}"]`, style: { "line-color": rel(r), "target-arrow-color": rel(r), "line-style": r === "shared" || r === "data" ? "dashed" : r === "indirect" ? "dotted" : "solid" } })),
      { selector: 'edge[rel = "mutual"]', style: { "source-arrow-shape": "triangle", "source-arrow-color": rel("mutual") } },
      { selector: ":selected", style: { "border-width": 3.5, "underlay-color": v("--focus"), "underlay-opacity": 0.28 } },
      { selector: ".dim", style: { opacity: 0.12 } },
      { selector: "edge.hl", style: { opacity: 1, width: 3.2 } },
    ];
  }

  function impRenderGraph() {
    const d = imp.data.impact, host = $("#imp-cy");
    if (imp.cy) { imp.cy.destroy(); imp.cy = null; }
    host.innerHTML = "";
    if (!d.features.length) {
      host.innerHTML = `<div class="dm-alone"><b>${esc(d.starts.map((x) => x.label).join(" + "))}</b><span>No other feature, report or integration reads or writes what it is built on.</span>
        ${d.foundations.length ? `<p class="dm-tags"><em>Built on</em>${d.foundations.map((x) => `<span>${esc(x.label)}</span>`).join("")}</p>` : ""}</div>`;
      return;
    }
    if (!window.cytoscape) { host.innerHTML = `<p class="muted dm-pad">The graph library could not be loaded.</p>`; return; }
    const v = cyTheme(), { elements, rows } = impElements(d);
    host.style.height = `${Math.max(400, Math.min(760, rows * 70 + 200))}px`;
    imp.cy = cytoscape({ container: host, elements, style: impStyle(v), maxZoom: 1.6, minZoom: 0.3, autoungrabify: true, layout: { name: "preset", fit: true, padding: 44 } });
    attachZoom(imp.cy, host);
    refitOnResize(imp.cy, host, 44);
    imp.cy.on("tap", "node", (ev) => impSelect(ev.target.id(), true));
    imp.cy.on("tap", (ev) => { if (ev.target === imp.cy) impSelect("", true); });
    imp.cy.on("mouseover", "node", (ev) => { host.style.cursor = "pointer"; if (!imp.selected) ev.target.connectedEdges().addClass("hl"); });
    imp.cy.on("mouseout", "node", () => { host.style.cursor = ""; if (!imp.selected) imp.cy.edges().removeClass("hl"); });
    impStyleGraph();
  }

  // node halos follow the AI's risk; features the AI says are not reached fade back
  function impStyleGraph() {
    if (!imp.cy) return;
    const v = cyTheme(), tone = { high: v("--viz-high"), medium: v("--viz-medium"), low: v("--ok-dot") };
    imp.cy.batch(() => impFeatures().forEach((f) => {
      const n = imp.cy.getElementById(f.id); if (n.empty()) return;
      const r = impRisk(f);
      n.removeClass("none");
      if (impAssessed()) { if (r === "none") n.addClass("none").removeData("halo"); else n.data("halo", tone[r]); } else n.removeData("halo");
    }));
  }

  function impSelect(id, fromGraph = false) {
    imp.selected = imp.selected === id && !fromGraph ? "" : id;
    if (fromGraph && !id) imp.selected = "";
    if (imp.cy) {
      imp.cy.elements().removeClass("dim hl").unselect();
      if (imp.selected) {
        const n = imp.cy.getElementById(imp.selected);
        if (n.nonempty()) { imp.cy.elements().addClass("dim"); n.closedNeighborhood().removeClass("dim"); n.connectedEdges().addClass("hl"); n.select(); }
      }
    }
    $("#imp-detail").innerHTML = impDetail();
    $$(".dm-fcard").forEach((c) => c.classList.toggle("sel", c.dataset.id === imp.selected));
  }

  function impLegend() {
    return `<span class="dm-legend">${REL_ORDER.map((r) => `<span><i class="lg-rel rel-${r}"></i>${IMP_REL_SHORT[r]}</span>`).join("")}</span>`;
  }

  function renderImpact(d) {
    imp.data = d; imp.assess = null; imp.selected = ""; imp.risk = "all";
    foundBox(d, imp.query, false);
    const out = $("#map-out");
    if (!d.impact) {
      out.innerHTML = resultBar(imp.query) + emptyState(ICON.search, `No feature found for “${esc(imp.query)}”`, "Try the name people use for it, such as the screen or feature name.", `<div class="dm-chips">${chips("Try", examples, "data-q")}</div>`);
      return;
    }
    const i = d.impact, r = i.starts?.[0]?.risk;
    impPickDefault();
    out.innerHTML = `${resultBar(i.starts?.[0]?.label || imp.query, { pill: r?.level ? riskPill(r.level, `${r.level === "none" ? "Stands alone" : WF_RISK[r.level]}${r.dependents ? ` · ${r.dependents} depend on it` : ""}`) : "" })}
      ${imp.fallback ? `<p class="dm-callout"><b>“${esc(imp.query)}” is not one of the main features yet,</b> so this shows the closest screens in the code. Ask engineering to add it to the feature list (features.json) to see it as a whole feature.</p>` : ""}
      ${impSummary(i)}
      <div id="imp-verdict"></div>
      <section class="dm-work">
        <div class="dm-canvas-card"><div class="dm-toolbar">${impLegend()}<button class="btn ghost sm" id="imp-fit" type="button">${ICON.fit} Fit</button></div><div class="dm-stage"><div id="imp-cy" class="dm-canvas dm-canvas-product"></div><p class="dm-hint">Click a feature to see why it is connected</p></div></div>
        <aside class="dm-side dm-side-stack"><section class="dm-block" id="imp-assess"></section><section class="dm-block" id="imp-detail"></section>${impBuiltOn(i)}</aside>
      </section>
      <div id="imp-list"></div>
      ${impExportCard()}
      <div class="dm-foot">
        ${i.unchecked ? `<p>${plural(i.unchecked, "link")} could not be traced, so the map may be missing something. Treat it as a starting point and ask engineering to confirm.</p>` : ""}
        ${i.truncated ? `<p>Only the most closely connected features are shown.</p>` : ""}
        ${d.names_note ? `<p>${esc(d.names_note)}</p>` : ""}</div>`;
    impRenderGraph();
    impRefresh();
  }

  async function runAssess(ids) {
    imp.busy++; imp.assess = null;
    if ($("#imp-assess")) { $("#imp-verdict").innerHTML = impVerdict(); $("#imp-assess").innerHTML = impAssessCard(); }
    try {
      const a = await api("/api/impact/assess", { method: "POST", body: JSON.stringify({ q: imp.query, ids, description: imp.desc, depth: 3, workflow: imp.workflow || "" }) });
      a.byId = Object.fromEntries((a.affected || []).map((x) => [x.id, x]));
      imp.assess = a;
      impPickDefault();
    } catch (e) { toast(e.message, true); }
    finally { imp.busy--; impRefresh(); }
  }

  async function runImpact(ev, ids = "") {
    if (ev) ev.preventDefault();
    const q = ids ? imp.query : $("#map-q").value.trim();
    if (!q) { if (!ids) { $("#map-q").focus(); imp.workflow = ""; renderWorkflowHome(); } return; }
    if (wf.ready) await wf.ready;     // a link like ?map=roster can arrive before the feature list has loaded
    if (!ids && wf.list.length) {
      const m = matchWorkflows(q);
      if (m.length && (m[0].s >= 90 || m.length === 1 || m[0].s - m[1].s >= 20)) return runWorkflow(m[0].w.id);
      if (m.length) { imp.desc = $("#map-desc").value.trim(); renderWorkflowChooser(q, m); reveal($("#map-out")); return; }
    }
    imp.workflow = ""; imp.fallback = wf.list.length > 0;
    imp.query = q; imp.desc = $("#map-desc").value.trim();
    remember(q); paintSuggest(); crumbs(q);
    $("#map-go").disabled = true;
    $("#map-out").innerHTML = resultBar(q) + skeleton("Finding connected features");
    try {
      const d = await api(`/api/impact?q=${encodeURIComponent(q)}&depth=3${ids ? "&ids=" + encodeURIComponent(ids) : ""}`);
      renderImpact(d); reveal($("#map-out"));
      if (d.impact && imp.desc) await runAssess(d.chosen.join(","));
    } catch (e) { $("#map-out").innerHTML = resultBar(q) + `<p class="error">${esc(e.message)}</p>`; }
    finally { $("#map-go").disabled = false; }
  }

  function wireImpact() {
    const out = $("#map-out");
    out.addEventListener("click", async (ev) => {
      if (mapMode() !== "product") return;
      const t = ev.target;
      const c = t.closest("[data-wf]");
      if (c) { runWorkflow(c.dataset.wf); window.scrollTo({ top: 0, behavior: reduceMotion() ? "auto" : "smooth" }); return; }
      if (!imp.data?.impact) return;
      if (t.closest("#imp-fit")) { imp.cy?.fit(undefined, 44); return; }
      if (t.closest("#imp-describe")) { $("#map-desc").focus(); $("#map-desc").scrollIntoView({ block: "center", behavior: reduceMotion() ? "auto" : "smooth" }); return; }
      if (t.closest("#imp-retry")) { runAssess(imp.data.chosen.join(",")); return; }
      const rf = t.closest("[data-refocus]");
      if (rf) {
        if (imp.workflow) await runWorkflow(rf.dataset.refocus);
        else { $("#map-q").value = impName(rf.dataset.refocus); imp.query = $("#map-q").value; await runImpact(null, rf.dataset.refocus); }
        window.scrollTo({ top: 0, behavior: reduceMotion() ? "auto" : "smooth" });
        return;
      }
      const fr = t.closest("[data-irisk]");
      if (fr) { imp.risk = fr.dataset.irisk; $("#imp-list").innerHTML = impList(); return; }
      const f2 = t.closest("[data-ifmt]");
      if (f2) { imp.fmt = f2.dataset.ifmt; impRefresh(); return; }
      if (t.closest("#imp-copy")) { await copyText($("#imp-text").value, "Copied. Paste it into the PBI."); return; }
      if (t.closest("#imp-download")) { download($("#imp-text").value, `impact-${slug(imp.query)}.${imp.fmt === "markdown" ? "md" : "txt"}`); return; }
      if (t.matches("[data-itick]")) { t.checked ? imp.ticked.add(t.dataset.itick) : imp.ticked.delete(t.dataset.itick); impCountTicks(); return; }
      if (t.closest(".dm-tick")) return;
      const card = t.closest(".dm-fcard");
      if (card) { impSelect(card.dataset.id); if (imp.cy && imp.selected) imp.cy.animate({ center: { eles: imp.cy.getElementById(imp.selected) } }, { duration: reduceMotion() ? 0 : 250 }); }
    });
    out.addEventListener("keydown", (ev) => {
      const card = ev.target.closest?.(".dm-fcard");
      if (card && ev.target === card && (ev.key === "Enter" || ev.key === " ")) { ev.preventDefault(); card.click(); }
    });
    out.addEventListener("submit", async (ev) => {
      const f = ev.target.closest(".imp-rename"); if (!f) return;
      ev.preventDefault();
      try {
        await api("/api/feature/name", { method: "POST", body: JSON.stringify({ id: f.dataset.id, name: f.querySelector("input").value }) });
        toast("Name saved.");
        await runImpact(null, imp.data.chosen.join(","));
      } catch (e) { toast(e.message, true); }
    });
  }

  // ── the main features (workflows): named in features.json, connected by the code ──────────────────────────────
  const wf = { list: [], byId: {}, edges: [], cy: null, ready: null };
  const WF_RISK = { high: "High risk", medium: "Medium risk", low: "Low risk", none: "Stands alone" };
  const wfNorm = (s) => String(s || "").toLowerCase().replace(/[^a-z0-9]+/g, " ").trim();

  async function loadWorkflows() {
    try {
      const d = await api("/api/workflows");
      wf.list = d.workflows || []; wf.edges = d.edges || []; wf.byId = Object.fromEntries(wf.list.map((w) => [w.id, w]));
      if (wf.list.length) examples = wf.list.slice(0, 4).map((w) => w.name);
      paintSuggest();
    } catch { /* no feature list: the product view falls back to searching screens */ }
  }

  // Typo tolerance, as on the server: a word of 4-6 letters may be one letter off, a longer one two; a swap of two
  // neighbouring letters counts as one. Compared with whole words and with word starts (still typing).
  function typoDistance(x, y, k) {
    if (Math.abs(x.length - y.length) > k) return k + 1;
    let p2 = [], p = Array.from({ length: y.length + 1 }, (_, j) => j);
    for (let i = 1; i <= x.length; i++) {
      const c = [i];
      for (let j = 1; j <= y.length; j++) {
        c[j] = Math.min(p[j] + 1, c[j - 1] + 1, p[j - 1] + (x[i - 1] === y[j - 1] ? 0 : 1));
        if (i > 1 && j > 1 && x[i - 1] === y[j - 2] && x[i - 2] === y[j - 1]) c[j] = Math.min(c[j], p2[j - 2] + 1);
      }
      if (Math.min(...c) > k) return k + 1;
      p2 = p; p = c;
    }
    return Math.min(p[y.length], k + 1);
  }
  function typoMatch(q, name) {
    const qs = q.split(" ").filter(Boolean), ns = name.split(" ").filter(Boolean);
    if (!qs.length) return false;
    let fuzzy = false;
    const ok = qs.every((w) => {
      if (ns.some((t) => t.includes(w))) return true;
      const k = w.length < 4 ? 0 : w.length < 7 ? 1 : 2;
      if (!k) return false;
      const near = ns.some((t) => typoDistance(w, t, k) <= k || (t.length > w.length && typoDistance(w, t.slice(0, w.length), k) <= k));
      fuzzy = fuzzy || near;
      return near;
    });
    return ok && fuzzy;
  }

  // Which main features does a search mean? Scored on the name and its alternative names.
  function matchWorkflows(q) {
    const n = wfNorm(q); if (!n) return [];
    const out = [];
    for (const w of wf.list) {
      let s = 0;
      [w.name, ...(w.aliases || [])].map(wfNorm).forEach((a, i) => {
        const bonus = i === 0 ? 10 : 0;
        if (a === n) s = Math.max(s, 100 + bonus);
        else if (a.startsWith(n) || n.startsWith(a + " ") || n.endsWith(" " + a)) s = Math.max(s, 70 + bonus);
        else if ((" " + n + " ").includes(" " + a + " ")) s = Math.max(s, 60 + bonus);
        else if (n.length >= 3 && a.includes(n)) s = Math.max(s, 40 + bonus);
        else if (typoMatch(n, a)) s = Math.max(s, 20 + bonus);
      });
      if (s) out.push({ w, s });
    }
    return out.sort((x, y) => y.s - x.s);
  }

  function wfCard(w) {
    const r = w.risk || { level: "none", dependents: 0, used_by: [], relies_on: 0 };
    const total = Math.max(1, wf.list.length - 1), pct = Math.min(100, Math.round((r.dependents / total) * 100));
    const label = r.level === "none" ? (r.relies_on ? "Nothing depends on it" : "Stands alone") : WF_RISK[r.level];
    const users = r.used_by.slice(0, 2).join(", ") + (r.used_by.length > 2 ? ` +${r.used_by.length - 2}` : "");
    return `<button type="button" class="dm-wf risk-${esc(r.level)}" data-wf="${esc(w.id)}" aria-label="${esc(w.name)}, ${esc(label)}, ${pl(r.dependents, "feature")} depend on it">
      <span class="dm-wf-top"><b>${esc(w.name)}</b>
        <span class="dm-ring" style="--p:${pct}" title="${esc(label)}" aria-hidden="true"><span><strong>${r.dependents}</strong></span></span></span>
      <span class="dm-wf-sum">${esc(w.summary || "")}</span>
      <span class="dm-wf-foot">${r.dependents ? `<span class="dm-wf-users" title="${esc(r.used_by.join(", "))}">Used by <b>${esc(users)}</b></span>` : `<span class="muted">No other feature uses it</span>`}
        ${r.relies_on ? `<span class="dm-wf-relies" title="Features this one itself relies on">Relies on ${r.relies_on}</span>` : ""}</span></button>`;
  }

  function wfOverview() {
    const n = (lv) => wf.list.filter((w) => (w.risk?.level || "none") === lv).length;
    const hi = n("high"), mid = n("medium"), lo = wf.list.length - hi - mid;
    const top = [...wf.list].sort((a, b) => (b.risk?.dependents || 0) - (a.risk?.dependents || 0)).slice(0, 5), max = Math.max(1, top[0]?.risk?.dependents || 1);
    return `<section class="dm-overview" aria-label="Risk overview">
      <div class="dm-ov-left"><span class="dm-sum-k">Across the product</span><h3><b>${wf.list.length}</b> features · <b class="t-high">${hi}</b> where a change is likely to break something</h3>
        <div class="dm-strip" role="img" aria-label="${hi} high, ${mid} medium, ${lo} low"><i class="s-high" style="flex:${hi}"></i><i class="s-medium" style="flex:${mid}"></i><i class="s-low" style="flex:${lo}"></i></div>
        <ul class="dm-ov-legend"><li><i class="s-high"></i>High risk <b>${hi}</b></li><li><i class="s-medium"></i>Medium <b>${mid}</b></li><li><i class="s-low"></i>Low or alone <b>${lo}</b></li></ul></div>
      <div class="dm-ov-right"><span class="dm-sum-k">Most depended on</span>${top.map((w) => `<button type="button" class="dm-bar-row" data-wf="${esc(w.id)}"><span>${esc(w.name)}</span><i class="dm-bar-t"><i class="r-${esc(w.risk?.level || "none")}" style="width:${Math.round(((w.risk?.dependents || 0) / max) * 100)}%"></i></i><b>${w.risk?.dependents || 0}</b></button>`).join("")}</div></section>`;
  }

  const wfMapIds = () => wf.list.filter((w) => ["high", "medium"].includes(w.risk?.level)).map((w) => w.id);
  const wfMapEdges = () => { const ids = new Set(wfMapIds()); return wf.edges.filter((e) => ids.has(e.source) && ids.has(e.target)); };
  function wfRingPositions(W, H) {
    const link = {};
    wfMapEdges().forEach((e) => { (link[e.source] ||= {})[e.target] = e.weight; (link[e.target] ||= {})[e.source] = e.weight; });
    const deg = (id) => Object.keys(link[id] || {}).length, left = wfMapIds().sort((a, b) => deg(b) - deg(a)), order = [];
    while (left.length) {
      const last = order[order.length - 1];
      const next = last ? left.reduce((best, id) => ((link[last]?.[id] || 0) > (link[last]?.[best] || 0) ? id : best), left[0]) : left[0];
      order.push(next); left.splice(left.indexOf(next), 1);
    }
    const n = order.length, rx = W * 0.37, ry = H * 0.37;
    return Object.fromEntries(order.map((id, i) => { const a = -Math.PI / 2 + (i * 2 * Math.PI) / n; return [id, { x: W / 2 + rx * Math.cos(a), y: H / 2 + ry * Math.sin(a) }]; }));
  }

  function renderWorkflowHome() {
    $("#map-found").classList.add("hidden");
    if (imp.cy) { imp.cy.destroy(); imp.cy = null; }
    const out = $("#map-out");
    if (!wf.list.length) { out.innerHTML = howItWorks("product"); return; }
    const tier = (...lv) => wf.list.filter((w) => lv.includes(w.risk?.level || "none")).sort((a, b) => (b.risk?.dependents || 0) - (a.risk?.dependents || 0) || a.name.localeCompare(b.name));
    const group = (title, note, items, cls) => items.length ? `<section class="dm-tier ${cls}"><header><i></i><h3>${title}</h3><span class="muted small">${note}</span><b>${items.length}</b></header><div class="dm-wf-grid">${items.map(wfCard).join("")}</div></section>` : "";
    const low = tier("low", "none");
    out.innerHTML = `${wfOverview()}
      ${group("High risk", "5 or more other features depend on them", tier("high"), "t-high")}${group("Medium risk", "2 to 4 other features depend on them", tier("medium"), "t-medium")}
      <section class="dm-canvas-card dm-network"><div class="dm-network-head"><div><h3>How the features connect</h3><p class="small muted">High and medium risk features. Arrows point to the feature being used. Select one to open it.</p></div>
          <span class="dm-legend"><span><i class="lg-risk r-high"></i>High risk</span><span><i class="lg-risk r-medium"></i>Medium</span><span><i class="lg-rel rel-mutual"></i>Depend on each other</span><span><i class="lg-rel rel-direct"></i>One uses the other</span><span><i class="lg-rel rel-shared"></i>Share data</span></span></div>
        <div id="wf-cy" class="dm-canvas dm-canvas-net"></div></section>
      ${low.length ? `<details class="dm-tier t-low dm-fold"><summary><i></i><h3>Low risk</h3><span class="muted small">1 or none depend on them</span><b>${low.length}</b><span class="dm-fold-go">Show</span></summary><div class="dm-wf-grid">${low.map(wfCard).join("")}</div></details>` : ""}`;
    if (!window.cytoscape || !wfMapIds().length) { $("#wf-cy").closest(".dm-network").classList.add("hidden"); return; }
    const v = cyTheme(), tone = (k) => v(`--rel-${k === "uses" ? "direct" : k}`), host = $("#wf-cy");
    if (wf.cy) wf.cy.destroy();
    wf.cy = cytoscape({ container: host, maxZoom: 1.6, minZoom: 0.3, autoungrabify: true,
      elements: [...wf.list.filter((w) => wfMapIds().includes(w.id)).map((w) => ({ data: { id: w.id, label: w.name, risk: w.risk?.level || "none" } })),
        ...wfMapEdges().map((e, i) => ({ data: { id: `e${i}`, source: e.from === e.source ? e.target : e.source, target: e.from === e.source ? e.source : e.target, kind: e.kind, w: 1.2 + Math.min(3.5, e.weight / 5) } }))],
      style: [
        { selector: "node", style: { ...pillStyle(v), "border-color": v("--brand") } },
        { selector: 'node[risk = "high"]', style: { "border-color": v("--sev-critical"), "background-color": v("--sev-critical-bg"), "border-width": 2 } },
        { selector: 'node[risk = "medium"]', style: { "border-color": v("--sev-medium"), "background-color": v("--sev-medium-bg"), "border-width": 2 } },
        { selector: "edge", style: { width: fx("w", 1.6), opacity: 0.55, "curve-style": "bezier", "line-color": v("--border-strong"), "target-arrow-shape": "triangle", "target-arrow-color": v("--border-strong"), "arrow-scale": 0.9, "overlay-opacity": 0 } },
        { selector: 'edge[kind = "uses"]', style: { "line-color": tone("uses"), "target-arrow-color": tone("uses") } },
        { selector: 'edge[kind = "mutual"]', style: { "line-color": tone("mutual"), "target-arrow-color": tone("mutual"), "source-arrow-shape": "triangle", "source-arrow-color": tone("mutual") } },
        { selector: 'edge[kind = "shared"]', style: { "line-color": tone("shared"), "line-style": "dashed", "target-arrow-shape": "none" } },
        { selector: ".dim", style: { opacity: 0.12 } }, { selector: "edge.hl", style: { opacity: 1, width: 3.4 } },
      ],
      layout: { name: "preset", positions: wfRingPositions(host.clientWidth || 1000, host.clientHeight || 520), fit: true, padding: 36 } });
    attachZoom(wf.cy, host);
    refitOnResize(wf.cy, host, 40);
    wf.cy.on("tap", "node", (ev) => { $("#map-q").value = wf.byId[ev.target.id()].name; runWorkflow(ev.target.id()); });
    wf.cy.on("mouseover", "node", (ev) => { host.style.cursor = "pointer"; wf.cy.elements().addClass("dim"); ev.target.closedNeighborhood().removeClass("dim"); ev.target.connectedEdges().addClass("hl"); });
    wf.cy.on("mouseout", "node", () => { host.style.cursor = ""; wf.cy.elements().removeClass("dim hl"); });
  }

  function renderWorkflowChooser(q, matches) {
    $("#map-found").classList.add("hidden");
    $("#map-out").innerHTML = `${resultBar("")}<section class="dm-choose"><h3>Which feature do you mean by “${esc(q)}”?</h3><p class="small muted">Several of the main features match. Pick one.</p>
      <div class="dm-wf-grid">${matches.map(({ w }) => wfCard(w)).join("")}</div></section>`;
  }

  async function runWorkflow(id, fromPop = false) {
    const w = wf.byId[id]; if (!w) return;
    if (!fromPop && history.state?.mapwf !== id) { try { history.pushState({ mapwf: id }, "", `?map=${encodeURIComponent(id)}`); } catch {} }
    crumbs(w.name);
    imp.query = w.name; imp.workflow = id; imp.fallback = false; imp.desc = $("#map-desc").value.trim();
    $("#map-q").value = w.name;
    remember(w.name); paintSuggest();
    $("#map-go").disabled = true;
    $("#map-out").innerHTML = resultBar(w.name) + skeleton("Finding connected features");
    try {
      const d = await api(`/api/workflows/impact?id=${encodeURIComponent(id)}`);
      renderImpact(d); reveal($("#map-out"));
      if (d.impact && imp.desc) await runAssess(id);
    } catch (e) { $("#map-out").innerHTML = resultBar(w.name) + `<p class="error">${esc(e.message)}</p>`; }
    finally { $("#map-go").disabled = false; }
  }

  // the two developer views lead into each other: the map for what to check, the code graph for everything connected
  function openInCodeGraph(q, focusId = "") {
    showView("explore-view");
    $("#explore-q").value = q;
    explore(null, focusId);   // the Code graph page (app.js)
  }
  function openAsChecklist(q, ids = "") {
    showView("map-view"); setMapMode("developer");
    $("#map-q").value = q; dev.query = q;
    runDev(null, ids);
  }

  // ═════════════════════════════════════════════════════════════════════════════════════════════════════════════════
  // Wiring
  // ═════════════════════════════════════════════════════════════════════════════════════════════════════════════════
  function suggestRow(it) {
    if (it.wf) return `<span class="dm-opt-dot feature"></span><span class="dm-opt-main"><b>${esc(it.wf.name)}</b><small>${esc(it.wf.summary || "Main feature")}</small></span><span class="dm-opt-kind">Feature</span>`;
    return `<span class="dm-opt-dot" data-layer="${esc(it.layer)}"></span><span class="dm-opt-main"><b>${esc(it.label)}</b><small>${esc(it.file || "")}</small></span><span class="dm-opt-kind">${esc(it.kind)}</span>`;
  }

  function wire() {
    setMapMode("product");     // browsers restore form values on reload: start from a known mode
    $("#map-form").addEventListener("submit", (ev) => runMap(ev));
    $$("[data-mapmode]").forEach((b) => b.addEventListener("click", () => {
      if (b.dataset.mapmode === mapMode()) return;
      setMapMode(b.dataset.mapmode);
      if ($("#map-q").value.trim()) runMap(null);
      else if (b.dataset.mapmode === "product") renderWorkflowHome();
      else { $("#map-out").innerHTML = howItWorks("developer"); $("#map-found").classList.add("hidden"); }
    }));
    $("#map-suggest").addEventListener("click", (ev) => { const sg = ev.target.closest("[data-q]"); if (sg) { $("#map-q").value = sg.dataset.q; runMap(null); } });
    $("#map-out").addEventListener("click", (ev) => {
      if (ev.target.closest("[data-mapback]")) { mapBack(); return; }
      const sg = ev.target.closest(".dm-empty [data-q]");
      if (sg) { $("#map-q").value = sg.dataset.q; runMap(null); }
    });
    $("#map-found").addEventListener("toggle", (ev) => { dev.foundOpen = ev.target.open; }, true);
    $("#map-found").addEventListener("change", (ev) => {
      if (!ev.target.matches("[data-pick]")) return;
      const ids = $$("#map-found [data-pick]:checked").map((c) => c.dataset.pick);
      if (ids.length) runMap(null, ids.join(","));
    });
    combo($("#map-q"), $("#map-options"), {
      fetch: async (q) => {
        const product = mapMode() === "product";
        const wfs = product ? matchWorkflows(q).slice(0, 5).map(({ w }) => ({ wf: w })) : [];
        const d = await api(`/api/depmap/suggest?q=${encodeURIComponent(q)}&mode=${mapMode()}&limit=${product ? 4 : 8}`);
        return [...wfs, ...d.items];
      },
      pick: (it) => {
        if (it.wf) { $("#map-q").value = it.wf.name; runWorkflow(it.wf.id); return; }
        $("#map-q").value = it.label;
        if (mapMode() === "product") { imp.query = it.label; runImpact(null, it.id); } else { dev.query = it.label; runDev(null, it.id); }
      },
      render: suggestRow,
    });
    document.addEventListener("keydown", (ev) => {   // "/" jumps to the search on the Dependencies pages
      if (ev.key !== "/" || ev.metaKey || ev.ctrlKey || /input|textarea|select/i.test(document.activeElement?.tagName || "")) return;
      if (state.view === "map-view") { ev.preventDefault(); $("#map-q").focus(); }
      else if (state.view === "explore-view") { ev.preventDefault(); $("#explore-q").focus(); }
    });
    document.addEventListener("keydown", (ev) => {
      if (ev.key !== "Escape") return;
      if (state.view === "map-view" && mapMode() === "developer" && (dev.selected || dev.edge)) devSelect("");
      else if (state.view === "map-view" && imp.selected) impSelect("", true);
    });
    wireDev(); wireImpact();
    $("#map-out").innerHTML = howItWorks("product");
    window.addEventListener("popstate", (ev) => {
      if (state.view !== "map-view" || mapMode() === "developer") return;
      const id = ev.state?.mapwf;
      if (id && wf.byId[id]) runWorkflow(id, true); else mapHome();
    });
    document.addEventListener("prr:view", (ev) => {
      syncChrome();
      if (ev.detail === "map-view") {
        crumbs(mapMode() === "developer" ? (dev.data ? dev.query : "") : (imp.data ? imp.query : ""));
        if (mapMode() === "product" && !imp.data && !$("#map-q").value.trim() && wf.list.length) renderWorkflowHome();
      }
    });
    document.addEventListener("prr:theme", () => {
      dev.lg?.restyle();
      if (state.view === "map-view" && mapMode() === "product") { if ($("#imp-cy") && imp.data?.impact) impRenderGraph(); else if ($("#wf-cy")) renderWorkflowHome(); }
    });
    wf.ready = loadWorkflows();
    wf.ready.then(() => { if (state.view === "map-view" && !$("#map-q").value.trim() && mapMode() === "product" && !imp.data) renderWorkflowHome(); });
  }

  /** ?map=<feature>[&mode=developer][&desc=…] opens the Dependency map (?explore= is handled by app.js). */
  function route(params) {
    const mp = params.get("map");
    if (mp) {
      showView("map-view");
      if (params.get("mode") === "developer") setMapMode("developer");
      $("#map-q").value = mp;
      if (params.get("desc")) $("#map-desc").value = params.get("desc");
      runMap(null);
      return true;
    }
    return false;
  }

  window.depmap = { route, openInCodeGraph, openAsChecklist };
  document.addEventListener("DOMContentLoaded", wire);
})();
