/* ==========================================================================
   AeroFlow Dispatch Studio — Interactive DAG Workbench & OFP Controller
   ========================================================================== */

(function () {
  "use strict";

  const state = {
    socketTypes: {},
    categories: [],
    schemas: {},
    schemaList: [],
    workflows: [],
    workflow: { name: "Untitled Dispatch", description: "", nodes: [], edges: [] },
    results: {},
    telemetry: null,
    provenanceLedger: [],
    referenceUtc: null,
    health: null,
    apiKey: sessionStorage.getItem("aeroflow_api_key") || "",
    selectedNodeId: null,
    inspectorTab: "params",
    inspectorOpen: true,
    ofpViewMode: "structured",
    activeOfpNodeId: null,
    view: { x: 40, y: 60, zoom: 0.72 },
    connecting: null,
    panning: null,
    draggingNode: null,
    paletteStagePos: null,
    autoTimer: null,
  };

  const dom = {
    brandVer: document.getElementById("brand-ver"),
    workflowSelect: document.getElementById("workflow-select"),
    btnRun: document.getElementById("btn-run"),
    btnForceRun: document.getElementById("btn-force-run"),
    btnRefreshLive: document.getElementById("btn-refresh-live"),
    chkAutoRun: document.getElementById("chk-auto-run"),
    btnOpenOfp: document.getElementById("btn-open-ofp"),
    telemetryPill: document.getElementById("telemetry-pill"),
    btnAutoLayout: document.getElementById("btn-auto-layout"),
    btnImport: document.getElementById("btn-import"),
    btnExport: document.getElementById("btn-export"),
    btnReload: document.getElementById("btn-reload"),
    btnToggleInspector: document.getElementById("btn-toggle-inspector"),
    fileImportInput: document.getElementById("file-import-input"),
    moduleCount: document.getElementById("module-count"),
    moduleSearch: document.getElementById("module-search"),
    moduleList: document.getElementById("module-list"),
    viewport: document.getElementById("canvas-viewport"),
    stage: document.getElementById("canvas-stage"),
    edgesGroup: document.getElementById("edges-group"),
    tempWire: document.getElementById("temp-wire"),
    nodesLayer: document.getElementById("nodes-layer"),
    hudReleaseDot: document.getElementById("hud-release-dot"),
    hudScenarioName: document.getElementById("hud-scenario-name"),
    btnZoomOut: document.getElementById("btn-zoom-out"),
    btnZoomIn: document.getElementById("btn-zoom-in"),
    zoomReadout: document.getElementById("zoom-readout"),
    btnFit: document.getElementById("btn-fit"),
    btnClearCache: document.getElementById("btn-clear-cache"),
    btnPalette: document.getElementById("btn-palette"),
    socketLegend: document.getElementById("socket-legend"),
    toastStack: document.getElementById("toast-stack"),
    inspector: document.getElementById("inspector"),
    inspTitle: document.getElementById("insp-title"),
    inspSub: document.getElementById("insp-sub"),
    inspectorContent: document.getElementById("inspector-content"),
    paletteBackdrop: document.getElementById("palette-backdrop"),
    paletteInput: document.getElementById("palette-input"),
    paletteList: document.getElementById("palette-list"),
    ofpBackdrop: document.getElementById("ofp-backdrop"),
    ofpModalBadge: document.getElementById("ofp-modal-badge"),
    ofpModalTitle: document.getElementById("ofp-modal-title"),
    ofpModalBody: document.getElementById("ofp-modal-body"),
    btnCopyOfp: document.getElementById("btn-copy-ofp"),
    btnExportOfp: document.getElementById("btn-export-ofp"),
    btnCloseOfp: document.getElementById("btn-close-ofp"),
    authBackdrop: document.getElementById("auth-backdrop"),
    authForm: document.getElementById("auth-form"),
    authKeyInput: document.getElementById("auth-key-input"),
    authError: document.getElementById("auth-error"),
  };

  /* -------------------- Utilities -------------------- */

  function esc(val) {
    return String(val ?? "")
      .replace(/&/g, "&amp;")
      .replace(/</g, "&lt;")
      .replace(/>/g, "&gt;")
      .replace(/"/g, "&quot;");
  }

  function toast(msg, kind = "info", ttl = 2800) {
    const el = document.createElement("div");
    el.className = `toast ${kind}`;
    el.textContent = msg;
    dom.toastStack.appendChild(el);
    setTimeout(() => {
      el.style.opacity = "0";
      el.style.transition = "opacity 0.2s ease";
      setTimeout(() => el.remove(), 220);
    }, ttl);
  }

  function showAuthModal(msg = "") {
    if (msg) {
      dom.authError.textContent = msg;
      dom.authError.hidden = false;
    } else {
      dom.authError.hidden = true;
    }
    dom.authBackdrop.hidden = false;
    dom.authKeyInput.focus();
  }

  async function api(path, opts = {}) {
    const headers = { "Content-Type": "application/json", ...(opts.headers || {}) };
    if (state.apiKey) {
      headers["Authorization"] = `Bearer ${state.apiKey}`;
    }
    const resp = await fetch(path, { ...opts, headers });
    const data = await resp.json().catch(() => ({}));
    if (resp.status === 401) {
      state.apiKey = "";
      sessionStorage.removeItem("aeroflow_api_key");
      showAuthModal(data.detail || "API Key 验证失败，请重新输入。");
      throw new Error(data.detail || "Unauthorized (401)");
    }
    if (!resp.ok) throw new Error(data.detail || `HTTP ${resp.status}`);
    return data;
  }

  function screenToStage(cx, cy) {
    const r = dom.viewport.getBoundingClientRect();
    return {
      x: (cx - r.left - state.view.x) / state.view.zoom,
      y: (cy - r.top - state.view.y) / state.view.zoom,
    };
  }

  function applyTransform() {
    dom.stage.style.transform = `translate(${state.view.x}px, ${state.view.y}px) scale(${state.view.zoom})`;
    dom.zoomReadout.textContent = `${Math.round(state.view.zoom * 100)}%`;
  }

  function uid(prefix = "n") {
    return `${prefix}_${Math.random().toString(36).slice(2, 8)}`;
  }

  /* -------------------- Bootstrap -------------------- */

  async function bootstrapWorkspace() {
    await loadSchemas(false);
    await loadWorkflowList();
    if (state.workflows.length > 0) {
      await loadWorkflowById(state.workflows[0].id);
    }
  }

  async function init() {
    bindEvents();
    try {
      const health = await fetch("/api/health").then((r) => r.json());
      state.health = health;
      if (health?.version && dom.brandVer) {
        const parts = String(health.version).split(".");
        dom.brandVer.textContent = `v${parts[0]}.${parts[1] || "0"}`;
      }
      if (health?.auth_required && !state.apiKey) {
        showAuthModal("");
        return;
      }
      await bootstrapWorkspace();
    } catch (err) {
      toast(`Init failed: ${err.message}`, "error", 5000);
    }
  }

  async function loadSchemas(reload = false) {
    const data = reload
      ? await api("/api/nodes/reload", { method: "POST" })
      : await api("/api/nodes");
    state.socketTypes = data.socket_types || {};
    state.categories = data.categories || [];
    state.schemaList = data.nodes || [];
    state.schemas = {};
    for (const s of state.schemaList) state.schemas[s.node_type] = s;
    dom.moduleCount.textContent = String(state.schemaList.length);
    renderModuleRail();
    renderSocketLegend();
  }

  async function loadWorkflowList() {
    const data = await api("/api/workflows");
    state.workflows = data.workflows || [];
    dom.workflowSelect.innerHTML = "";
    for (const wf of state.workflows) {
      const o = document.createElement("option");
      o.value = wf.id;
      o.textContent = wf.name;
      dom.workflowSelect.appendChild(o);
    }
  }

  async function loadWorkflowById(id) {
    const wf = await api(`/api/workflows/${encodeURIComponent(id)}`);
    setWorkflow(wf);
    await executeGraph(false, false);
    requestAnimationFrame(() => requestAnimationFrame(fitView));
  }

  function setWorkflow(wf) {
    state.workflow = {
      name: wf.name || wf.workflow_name || "Dispatch Workflow",
      description: wf.description || "",
      nodes: JSON.parse(JSON.stringify(wf.nodes || [])),
      edges: JSON.parse(JSON.stringify(wf.edges || [])),
    };
    if (wf.reference_utc) {
      state.workflow.reference_utc = wf.reference_utc;
    }
    state.results = {};
    state.telemetry = null;
    state.provenanceLedger = [];
    state.referenceUtc = null;
    state.selectedNodeId = state.workflow.nodes[0]?.id || null;
    dom.hudScenarioName.textContent = state.workflow.name;
    dom.hudReleaseDot.className = "hud-scenario-dot";

    renderNodes();
    requestAnimationFrame(() => {
      renderEdges();
      renderInspector();
    });
  }

  /* -------------------- Module Library & Legend -------------------- */

  function renderModuleRail() {
    const q = dom.moduleSearch.value.trim().toLowerCase();
    const groups = new Map();
    for (const s of state.schemaList) {
      const hay = `${s.title} ${s.subtitle} ${s.category} ${s.node_type} ${s.standard_ref}`.toLowerCase();
      if (q && !hay.includes(q)) continue;
      if (!groups.has(s.category)) groups.set(s.category, []);
      groups.get(s.category).push(s);
    }
    dom.moduleList.innerHTML = "";
    for (const [cat, list] of groups.entries()) {
      const wrap = document.createElement("div");
      wrap.innerHTML = `<div class="mod-cat-title">${esc(cat)}</div>`;
      const box = document.createElement("div");
      box.className = "mod-cat-items";
      for (const s of list) {
        const btn = document.createElement("button");
        btn.type = "button";
        btn.className = "mod-item";
        btn.innerHTML = `
          <div class="mod-item-top">
            <span class="mod-item-title">${esc(s.title)}</span>
            ${s.is_modifier ? `<span class="tag-mod">MOD</span>` : ""}
          </div>
          <div class="mod-item-sub">${esc(s.subtitle)}</div>
        `;
        btn.addEventListener("click", () => addNode(s.node_type));
        box.appendChild(btn);
      }
      wrap.appendChild(box);
      dom.moduleList.appendChild(wrap);
    }
  }

  function renderSocketLegend() {
    dom.socketLegend.innerHTML = "";
    for (const meta of Object.values(state.socketTypes)) {
      const span = document.createElement("span");
      span.className = "legend-item";
      span.innerHTML = `<span class="legend-dot" style="background:${meta.color}"></span><span>${esc(meta.label_zh)}</span>`;
      dom.socketLegend.appendChild(span);
    }
  }

  /* -------------------- Node Rendering -------------------- */

  function addNode(nodeType, customPos = null) {
    const s = state.schemas[nodeType];
    if (!s) return;
    let pos = customPos;
    if (!pos) {
      const r = dom.viewport.getBoundingClientRect();
      const c = screenToStage(r.left + r.width / 2, r.top + r.height / 2);
      pos = { x: Math.round(c.x - 134), y: Math.round(c.y - 80) };
    }
    const defaults = {};
    for (const p of s.params || []) defaults[p.name] = p.default;
    const node = { id: uid("n"), type: nodeType, position: pos, params: defaults };
    state.workflow.nodes.push(node);
    state.selectedNodeId = node.id;
    renderNodes();
    requestAnimationFrame(() => {
      renderEdges();
      renderInspector();
    });
  }

  function removeNode(nodeId) {
    state.workflow.nodes = state.workflow.nodes.filter((n) => n.id !== nodeId);
    state.workflow.edges = state.workflow.edges.filter((e) => e.source !== nodeId && e.target !== nodeId);
    delete state.results[nodeId];
    if (state.selectedNodeId === nodeId) state.selectedNodeId = null;
    renderNodes();
    requestAnimationFrame(() => {
      renderEdges();
      renderInspector();
    });
  }

  function renderNodes() {
    dom.nodesLayer.innerHTML = "";
    for (const node of state.workflow.nodes) {
      const el = buildNodeElement(node);
      if (el) dom.nodesLayer.appendChild(el);
    }
  }

  function buildNodeElement(node) {
    const schema = state.schemas[node.type];
    if (!schema) return null;
    const res = state.results[node.id];

    const card = document.createElement("div");
    card.className = "node-card";
    card.dataset.nodeId = node.id;
    if (["route_map", "fuel_bar", "cg_envelope", "compliance_matrix", "scenario_diff"].includes(schema.widget)) {
      card.classList.add("is-instrument");
    }
    if (state.selectedNodeId === node.id) card.classList.add("is-selected");
    const badData = ["INVALID", "EXPIRED", "UNAVAILABLE"].includes(res?.provenance?.status);
    if (res?.ui?.decision === "NO-GO" || badData) card.classList.add("is-nogo");

    card.style.left = `${node.position.x}px`;
    card.style.top = `${node.position.y}px`;

    card.addEventListener("mousedown", () => {
      if (state.selectedNodeId !== node.id) {
        state.selectedNodeId = node.id;
        syncSelectionHighlight();
        renderInspector();
      }
    });

    // 1. Header
    const head = document.createElement("div");
    head.className = "node-head";
    const execHtml = !res
      ? `<span class="exec-chip idle">IDLE</span>`
      : res.cache_hit
      ? `<span class="exec-chip cached" title="Unchanged subgraph resolved from provenance-aware hash cache">CACHE</span>`
      : `<span class="exec-chip executed">${res.duration_ms}ms</span>`;

    head.innerHTML = `
      <div class="node-head-left">
        ${schema.is_modifier ? `<span class="tag-mod">MOD</span>` : ""}
        <span class="node-title">${esc(schema.title)}</span>
      </div>
      <div class="node-head-right">
        ${execHtml}
        <button type="button" class="node-close" title="删除节点">×</button>
      </div>
    `;
    head.querySelector(".node-close").addEventListener("click", (e) => {
      e.stopPropagation();
      removeNode(node.id);
    });
    head.addEventListener("mousedown", (e) => {
      if (e.target.closest(".node-close")) return;
      e.stopPropagation();
      state.selectedNodeId = node.id;
      syncSelectionHighlight();
      renderInspector();
      const pt = screenToStage(e.clientX, e.clientY);
      state.draggingNode = {
        nodeId: node.id,
        el: card,
        ox: pt.x - node.position.x,
        oy: pt.y - node.position.y,
      };
    });
    card.appendChild(head);

    // 2. Typed I/O Ports
    if (schema.inputs.length || schema.outputs.length) {
      const ports = document.createElement("div");
      ports.className = "node-ports";

      const inCol = document.createElement("div");
      inCol.className = "port-col in";
      for (const p of schema.inputs) {
        const meta = state.socketTypes[p.type] || { color: "#64748b" };
        const row = document.createElement("div");
        row.className = "port-row in";
        row.innerHTML = `
          <span class="port-dot" data-nid="${esc(node.id)}" data-port="${esc(p.name)}" data-type="${esc(p.type)}" data-dir="in" style="background:${meta.color}" title="${esc(p.label)} (${esc(p.type)})"></span>
          <span class="port-name">${esc(p.label)}${p.optional ? "?" : ""}</span>
        `;
        const dot = row.querySelector(".port-dot");
        dot.addEventListener("mouseup", (ev) => finishWire(ev, node.id, p.name, p.type));
        dot.addEventListener("dblclick", (ev) => {
          ev.stopPropagation();
          disconnectInput(node.id, p.name);
        });
        inCol.appendChild(row);
      }

      const outCol = document.createElement("div");
      outCol.className = "port-col out";
      for (const p of schema.outputs) {
        const meta = state.socketTypes[p.type] || { color: "#64748b" };
        const row = document.createElement("div");
        row.className = "port-row out";
        row.innerHTML = `
          <span class="port-dot" data-nid="${esc(node.id)}" data-port="${esc(p.name)}" data-type="${esc(p.type)}" data-dir="out" style="background:${meta.color}" title="Drag to connect · ${esc(p.type)}"></span>
          <span class="port-name">${esc(p.label)}</span>
        `;
        row.querySelector(".port-dot").addEventListener("mousedown", (ev) => startWire(ev, node.id, p.name, p.type, meta.color));
        outCol.appendChild(row);
      }

      ports.appendChild(inCol);
      ports.appendChild(outCol);
      card.appendChild(ports);
    }

    // 3. Inline Quick Toggle ONLY for stackable Modifier nodes (e.g., MEL)
    if (schema.is_modifier) {
      const bar = document.createElement("div");
      bar.className = "mod-quick-bar";
      const enabled = Boolean(node.params?.enabled ?? true);
      const melId = node.params?.mel_id || "NONE";
      bar.innerHTML = `
        <span class="mod-quick-label">${esc(melId)}</span>
        <label class="switch" title="启用/旁路此构型修正">
          <input type="checkbox" ${enabled ? "checked" : ""} />
          <span class="switch-track"></span>
        </label>
      `;
      const chk = bar.querySelector("input");
      chk.addEventListener("mousedown", (e) => e.stopPropagation());
      chk.addEventListener("change", () => {
        if (!node.params) node.params = {};
        node.params.enabled = chk.checked;
        if (state.selectedNodeId === node.id) renderInspector();
        scheduleAutoRun();
      });
      card.appendChild(bar);
    }

    // 4. Compact KPI Telemetry Strip
    if (res?.kpi && res.kpi.length > 0) {
      const kpi = document.createElement("div");
      kpi.className = "kpi-grid";
      kpi.innerHTML = res.kpi
        .map((item) => `<div class="kpi-cell"><div class="kpi-k">${esc(item.k)}</div><div class="kpi-v">${esc(item.v)}</div></div>`)
        .join("");
      card.appendChild(kpi);
    }

    // 5. Miniature Precision Aviation Instrument
    if (res?.ui && schema.widget) {
      const inst = document.createElement("div");
      inst.className = "node-instrument";
      inst.appendChild(renderInstrument(schema.widget, res.ui, node.id));
      card.appendChild(inst);
    }

    // 6. Crisp Footer Summary
    const foot = document.createElement("div");
    foot.className = "node-foot";
    foot.textContent = res ? res.summary : schema.subtitle;
    foot.title = foot.textContent;
    card.appendChild(foot);

    return card;
  }

  function syncSelectionHighlight() {
    dom.nodesLayer.querySelectorAll(".node-card").forEach((el) => {
      el.classList.toggle("is-selected", el.dataset.nodeId === state.selectedNodeId);
    });
  }

  /* -------------------- Inline Aviation Instruments -------------------- */

  function renderInstrument(widget, ui, nodeId) {
    const el = document.createElement("div");

    if (widget === "mel_status") {
      const tags = (ui.tags || [])
        .map((t) => `<span class="tag-chip ${ui.active ? "" : "muted"}">${esc(t)}</span>`)
        .join("");
      el.innerHTML = `<div class="tag-row">${tags}</div>`;
      return el;
    }

    if (widget === "wx_panel") {
      const meta = ui._meta || {};
      const status = meta.overall_status || "VALID";
      const srcLabel = meta.mode === "LIVE_NOAA" ? "LIVE · NOAA AWC" : "MANUAL METAR";
      const statusCls = status === "VALID" ? "ok" : "danger";
      const header = `
        <div class="wx-source-bar">
          <span>${esc(srcLabel)}</span>
          <span class="tag-chip ${statusCls}">${esc(status)}</span>
        </div>
      `;
      const rows = ["dep", "dest", "altn", "altn2"].map((k) => {
        const w = ui[k];
        if (!w) return "";
        if (!w.is_valid) {
          const reason = (w.validation_errors && w.validation_errors[0]) || w.data_status || "INVALID";
          return `
            <div class="strip-row">
              <span><span class="strip-icao">${esc(w.icao)}</span> ${esc(w.role)}</span>
              <span class="tag-chip danger" title="${esc(reason)}">${esc(w.data_status)}</span>
            </div>`;
        }
        const ceil = w.ceiling_m >= 3000 ? "UNL" : `${w.ceiling_m}m`;
        const flag = w.has_thunderstorm ? `<span class="tag-chip danger">TS</span>` : w.is_wet_runway ? `<span class="tag-chip">WET</span>` : "";
        return `
          <div class="strip-row">
            <span><span class="strip-icao">${esc(w.icao)}</span> ${esc(w.role)}</span>
            <span>${w.vis_m}m · ${ceil} · XW ${w.wind_components.peak_crosswind_kt}kt</span>
            ${flag}
          </div>`;
      });
      el.innerHTML = header + rows.join("");
      return el;
    }

    if (widget === "upper_air_panel") {
      if (!ui.is_valid) {
        el.innerHTML = `
          <div class="verdict-bar NO-GO" style="margin-bottom:0">
            <span>UPPER AIR UNAVAILABLE</span>
          </div>`;
        return el;
      }
      const prov = ui.provenance || {};
      const isLive = prov.mode === "LIVE" || prov.mode === "CACHED_LIVE";
      const header = `
        <div class="wx-source-bar">
          <span>${isLive ? "LIVE · GFS PRESSURE" : "MANUAL PROFILE"}</span>
          <span class="tag-chip ${isLive ? "live" : "muted"}">FL${esc(ui.cruise_fl)}</span>
        </div>
      `;
      const rows = (ui.samples || []).slice(0, 4).map((s) => {
        const dir = String(Math.round(s.wind_dir_deg)).padStart(3, "0");
        const spd = Math.round(s.wind_speed_kt);
        const comp = Math.round(s.wind_comp_kt);
        return `
          <div class="strip-row">
            <span class="strip-icao">${esc(s.ident)}</span>
            <span>${dir}°/${spd}kt (${comp >= 0 ? "+" : ""}${comp}kt)</span>
            <span>${s.oat_c >= 0 ? "+" : ""}${s.oat_c}°C</span>
          </div>`;
      });
      el.innerHTML = header + rows.join("");
      return el;
    }

    if (widget === "notam_panel") {
      const feedWarn = ui.data_status && ui.data_status !== "VALID"
        ? `<div class="verdict-bar NO-GO"><span>NOTAM FEED ${esc(ui.data_status)}</span></div>`
        : "";
      const rows = (ui.alerts || []).slice(0, 3).map((a) => {
        const cls = a.severity === "CRITICAL" ? "danger" : a.severity === "HIGH" ? "" : "muted";
        return `
          <div class="strip-row">
            <span class="strip-icao">${esc(a.icao)}</span>
            <span class="tag-chip ${cls}">${esc(a.tag)}</span>
          </div>`;
      });
      el.innerHTML = feedWarn + (rows.join("") || `<div class="strip-row"><span>NO ACTIVE NOTAM</span></div>`);
      return el;
    }

    if (widget === "route_map") {
      el.innerHTML = buildRouteSvg(ui);
      return el;
    }

    if (widget === "fuel_bar") {
      const total = Math.max(ui.block_fuel_kg, 1);
      const segs = (ui.segments || [])
        .filter((s) => s.kg > 0)
        .map((s) => `<div style="width:${(s.kg / total) * 100}%;background:${s.color}" title="${s.label}: ${s.kg}kg"></div>`)
        .join("");
      const cells = (ui.segments || [])
        .map((s) => `<div class="fuel-cell"><span><i class="swatch" style="background:${s.color}"></i>${s.label}</span><strong>${s.kg}</strong></div>`)
        .join("");
      el.innerHTML = `<div class="fuel-bar">${segs}</div><div class="fuel-ledger">${cells}</div>`;
      return el;
    }

    if (widget === "cg_envelope") {
      el.innerHTML = buildCgSvg(ui);
      return el;
    }

    if (widget === "compliance_matrix") {
      const pills = (ui.checks || [])
        .map((c) => `<div class="gate-pill ${c.status}" title="${esc(c.clause + ': ' + c.detail)}"><span>${esc(c.code)}</span><span>${c.status}</span></div>`)
        .join("");
      el.innerHTML = `
        <div class="verdict-bar ${ui.decision}">
          <span>${esc(ui.verdict)}</span>
        </div>
        <div class="gate-grid">${pills}</div>
      `;
      return el;
    }

    if (widget === "ofp_preview") {
      el.innerHTML = `
        <div class="verdict-bar ${ui.decision}" style="margin-bottom:0">
          <span>${esc(ui.flight_no)} · ${esc(ui.dep_icao)}-${esc(ui.dest_icao)}</span>
          <span>${esc(ui.decision)}</span>
        </div>
        <button type="button" class="ofp-card-btn">打开完整 OFP & 审计账本</button>
      `;
      el.querySelector(".ofp-card-btn").addEventListener("click", (e) => {
        e.stopPropagation();
        openOfpModal(nodeId);
      });
      return el;
    }

    if (widget === "scenario_diff") {
      const a = ui.plan_a;
      const b = ui.plan_b;
      const d = ui.deltas;
      const f = (v, u) => `${v > 0 ? "+" : ""}${v}${u}`;
      el.innerHTML = `
        <table class="diff-table">
          <thead><tr><th>METRIC</th><th>${esc(ui.label_a)}</th><th>${esc(ui.label_b)}</th><th>DELTA</th></tr></thead>
          <tbody>
            <tr><td>RELEASE</td><td>${esc(a.decision)}</td><td>${esc(b.decision)}</td><td>-</td></tr>
            <tr><td>FL / M</td><td>FL${a.effective_fl}</td><td>FL${b.effective_fl}</td><td>${f(b.effective_fl - a.effective_fl, "")}</td></tr>
            <tr><td>TRIP</td><td>${a.trip_fuel_kg}kg</td><td>${b.trip_fuel_kg}kg</td><td style="color:${d.trip_fuel_kg > 0 ? "#f59e0b" : "#10b981"}">${f(d.trip_fuel_kg, "kg")}</td></tr>
            <tr><td>BLOCK</td><td>${a.block_fuel_kg}kg</td><td>${b.block_fuel_kg}kg</td><td>${f(d.block_fuel_kg, "kg")}</td></tr>
            <tr><td>EET</td><td>${a.eet_min}m</td><td>${b.eet_min}m</td><td>${f(d.eet_min, "m")}</td></tr>
            <tr><td>MARGIN</td><td>${a.underload_kg}kg</td><td>${b.underload_kg}kg</td><td>${f(d.underload_kg, "kg")}</td></tr>
          </tbody>
        </table>
        <div class="diff-rec">${esc(ui.recommendation)}</div>
      `;
      return el;
    }

    return el;
  }

  function buildRouteSvg(ui) {
    const pts = [ui.dep, ui.dest, ui.altn, ...(ui.altn2 ? [ui.altn2] : []), ...(ui.fixes || [])];
    const lats = pts.map((p) => p.lat);
    const lons = pts.map((p) => p.lon);
    const minLat = Math.min(...lats) - 1.1;
    const maxLat = Math.max(...lats) + 1.1;
    const minLon = Math.min(...lons) - 1.6;
    const maxLon = Math.max(...lons) + 1.6;
    const W = 310, H = 110, P = 18;
    const pr = (lat, lon) => ({
      x: P + ((lon - minLon) / Math.max(maxLon - minLon, 0.1)) * (W - P * 2),
      y: H - P - ((lat - minLat) / Math.max(maxLat - minLat, 0.1)) * (H - P * 2),
    });

    const pDep = pr(ui.dep.lat, ui.dep.lon);
    const pDest = pr(ui.dest.lat, ui.dest.lon);
    const pAltn = pr(ui.altn.lat, ui.altn.lon);
    const pAltn2 = ui.altn2 ? pr(ui.altn2.lat, ui.altn2.lon) : null;
    const fixLine = (ui.fixes || []).map((f) => {
      const q = pr(f.lat, f.lon);
      return `${q.x.toFixed(1)},${q.y.toFixed(1)}`;
    }).join(" ");
    const enrDots = (ui.fixes || [])
      .filter((f) => f.phase !== "DEP" && f.phase !== "DEST")
      .map((f) => {
        const q = pr(f.lat, f.lon);
        return `<circle cx="${q.x.toFixed(1)}" cy="${q.y.toFixed(1)}" r="2.2" fill="#93c5fd" />`;
      })
      .join("");
    const altn2Svg = pAltn2
      ? `
        <line x1="${pDest.x}" y1="${pDest.y}" x2="${pAltn2.x}" y2="${pAltn2.y}" stroke="#f59e0b" stroke-width="1.3" stroke-dasharray="3 3" opacity="0.85" />
        <circle cx="${pAltn2.x}" cy="${pAltn2.y}" r="2.8" fill="#f59e0b" stroke="#090c11" stroke-width="1.1" />
        <text x="${pAltn2.x}" y="${pAltn2.y - 7}" fill="#f59e0b" font-size="8" font-weight="600" font-family="JetBrains Mono" text-anchor="middle">${esc(ui.altn2.icao)}</text>
      `
      : "";

    return `
      <svg class="inst-svg" height="110" viewBox="0 0 ${W} ${H}">
        <rect width="${W}" height="${H}" rx="4" fill="#090c11" />
        <polyline points="${fixLine}" fill="none" stroke="#38bdf8" stroke-width="2" />
        <line x1="${pDest.x}" y1="${pDest.y}" x2="${pAltn.x}" y2="${pAltn.y}" stroke="#fb923c" stroke-width="1.5" stroke-dasharray="4 3" />
        ${altn2Svg}
        ${enrDots}
        <circle cx="${pDep.x}" cy="${pDep.y}" r="4" fill="#10b981" stroke="#090c11" stroke-width="1.5" />
        <text x="${pDep.x}" y="${pDep.y - 7}" fill="#edf2f7" font-size="9.5" font-weight="700" font-family="JetBrains Mono" text-anchor="middle">${esc(ui.dep.icao)}</text>
        <circle cx="${pDest.x}" cy="${pDest.y}" r="4" fill="#38bdf8" stroke="#090c11" stroke-width="1.5" />
        <text x="${pDest.x}" y="${pDest.y - 7}" fill="#edf2f7" font-size="9.5" font-weight="700" font-family="JetBrains Mono" text-anchor="middle">${esc(ui.dest.icao)}</text>
        <circle cx="${pAltn.x}" cy="${pAltn.y}" r="3.2" fill="#fb923c" stroke="#090c11" stroke-width="1.2" />
        <text x="${pAltn.x}" y="${pAltn.y + 12}" fill="#fb923c" font-size="8.5" font-weight="600" font-family="JetBrains Mono" text-anchor="middle">${esc(ui.altn.icao)}</text>
      </svg>
    `;
  }

  function buildCgSvg(ui) {
    const poly = ui.envelope || [];
    const pts = ui.points || [];
    const macs = [...poly.map((p) => p.mac), ...pts.map((p) => p.mac)];
    const wts = [...poly.map((p) => p.weight_kg), ...pts.map((p) => p.weight_kg)];
    const minM = Math.floor(Math.min(...macs) - 3);
    const maxM = Math.ceil(Math.max(...macs) + 3);
    const minW = Math.floor((Math.min(...wts) - 2000) / 1000) * 1000;
    const maxW = Math.ceil((Math.max(...wts) + 2500) / 1000) * 1000;

    const W = 310, H = 132, PL = 34, PR = 12, PT = 12, PB = 18;
    const mx = (m) => PL + ((m - minM) / Math.max(maxM - minM, 1)) * (W - PL - PR);
    const my = (w) => H - PB - ((w - minW) / Math.max(maxW - minW, 1)) * (H - PT - PB);

    const polyStr = poly.map((p) => `${mx(p.mac).toFixed(1)},${my(p.weight_kg).toFixed(1)}`).join(" ");
    const trajStr = pts.map((p) => `${mx(p.mac).toFixed(1)},${my(p.weight_kg).toFixed(1)}`).join(" ");
    const mtowY = my(ui.limits.mtow).toFixed(1);
    const mlwY = my(ui.limits.mlw).toFixed(1);

    const dots = pts.map((p, i) => {
      const cx = mx(p.mac);
      const cy = my(p.weight_kg);
      const fill = p.ok ? p.color : "#ef4444";
      let tx = cx, ty = cy + 12, anc = "middle";
      if (i === 1) ty = cy - 8;
      else if (i === 2) { tx = cx + 8; ty = cy + 3; anc = "start"; }
      return `
        <circle cx="${cx.toFixed(1)}" cy="${cy.toFixed(1)}" r="4.2" fill="${fill}" stroke="#090c11" stroke-width="1.4" />
        <text x="${tx.toFixed(1)}" y="${ty.toFixed(1)}" fill="${fill}" font-size="9" font-weight="700" font-family="JetBrains Mono" text-anchor="${anc}">${p.label} ${p.mac}%</text>
      `;
    }).join("");

    return `
      <svg class="inst-svg" height="132" viewBox="0 0 ${W} ${H}">
        <rect width="${W}" height="${H}" rx="4" fill="#090c11" />
        <line x1="${PL}" y1="${mtowY}" x2="${W - PR}" y2="${mtowY}" stroke="rgba(245,158,11,0.35)" stroke-dasharray="3 3" />
        <text x="${PL - 4}" y="${Number(mtowY) + 3}" fill="#f59e0b" font-size="8" font-family="JetBrains Mono" text-anchor="end">${(ui.limits.mtow / 1000).toFixed(0)}t</text>
        <line x1="${PL}" y1="${mlwY}" x2="${W - PR}" y2="${mlwY}" stroke="rgba(16,185,129,0.35)" stroke-dasharray="3 3" />
        <text x="${PL - 4}" y="${Number(mlwY) + 3}" fill="#10b981" font-size="8" font-family="JetBrains Mono" text-anchor="end">${(ui.limits.mlw / 1000).toFixed(0)}t</text>
        <polygon points="${polyStr}" fill="rgba(16,185,129,0.1)" stroke="#10b981" stroke-width="1.5" />
        <polyline points="${trajStr}" fill="none" stroke="rgba(237,242,247,0.45)" stroke-width="1.2" stroke-dasharray="2 2" />
        ${dots}
        <text x="${W / 2}" y="${H - 4}" fill="#5f7086" font-size="8" font-family="JetBrains Mono" text-anchor="middle">${esc(ui.aircraft_code)} · CG ENVELOPE (%MAC)</text>
      </svg>
    `;
  }

  /* -------------------- Wires -------------------- */

  function portCoords(nid, port, dir) {
    const sel = `.port-dot[data-nid="${CSS.escape(nid)}"][data-port="${CSS.escape(port)}"][data-dir="${dir}"]`;
    const dot = dom.nodesLayer.querySelector(sel);
    if (!dot) return null;
    const dr = dot.getBoundingClientRect();
    const sr = dom.stage.getBoundingClientRect();
    return {
      x: (dr.left + dr.width / 2 - sr.left) / state.view.zoom,
      y: (dr.top + dr.height / 2 - sr.top) / state.view.zoom,
    };
  }

  function bezier(x1, y1, x2, y2) {
    const dx = Math.max(Math.abs(x2 - x1) * 0.46, 52);
    return `M ${x1} ${y1} C ${x1 + dx} ${y1}, ${x2 - dx} ${y2}, ${x2} ${y2}`;
  }

  function renderEdges() {
    dom.edgesGroup.innerHTML = "";
    for (const e of state.workflow.edges) {
      const p1 = portCoords(e.source, e.source_port, "out");
      const p2 = portCoords(e.target, e.target_port, "in");
      if (!p1 || !p2) continue;

      const sn = state.workflow.nodes.find((n) => n.id === e.source);
      const ss = sn ? state.schemas[sn.type] : null;
      const pm = ss?.outputs?.find((p) => p.name === e.source_port);
      const color = state.socketTypes[pm?.type]?.color || "#64748b";
      const d = bezier(p1.x, p1.y, p2.x, p2.y);

      const g = document.createElementNS("http://www.w3.org/2000/svg", "g");
      const hit = document.createElementNS("http://www.w3.org/2000/svg", "path");
      hit.setAttribute("class", "edge-hit");
      hit.setAttribute("d", d);
      const path = document.createElementNS("http://www.w3.org/2000/svg", "path");
      path.setAttribute("class", "edge-path");
      path.setAttribute("d", d);
      path.setAttribute("stroke", color);

      const onDel = (ev) => {
        ev.stopPropagation();
        state.workflow.edges = state.workflow.edges.filter((x) => x.id !== e.id);
        renderEdges();
      };
      hit.addEventListener("click", onDel);
      path.addEventListener("click", onDel);
      g.appendChild(hit);
      g.appendChild(path);
      dom.edgesGroup.appendChild(g);
    }
  }

  function startWire(ev, nid, port, type, color) {
    ev.stopPropagation();
    const p = portCoords(nid, port, "out");
    if (!p) return;
    state.connecting = { nid, port, type, color, sx: p.x, sy: p.y };
    dom.tempWire.setAttribute("stroke", color);
    dom.nodesLayer.querySelectorAll('.port-dot[data-dir="in"]').forEach((dot) => {
      const ok = dot.dataset.type === type && dot.dataset.nid !== nid;
      dot.classList.toggle("compatible", ok);
      dot.classList.toggle("incompatible", !ok);
    });
  }

  function finishWire(ev, targetId, targetPort, targetType) {
    if (!state.connecting) return;
    ev.stopPropagation();
    const c = state.connecting;
    clearWire();
    if (c.nid === targetId) return;
    if (c.type !== targetType) {
      toast(`Type mismatch: ${c.type} -> ${targetType}`, "error");
      return;
    }
    state.workflow.edges = state.workflow.edges.filter(
      (e) => !(e.target === targetId && e.target_port === targetPort)
    );
    state.workflow.edges.push({
      id: uid("e"),
      source: c.nid,
      source_port: c.port,
      target: targetId,
      target_port: targetPort,
    });
    renderEdges();
    scheduleAutoRun();
  }

  function disconnectInput(targetId, targetPort) {
    state.workflow.edges = state.workflow.edges.filter(
      (e) => !(e.target === targetId && e.target_port === targetPort)
    );
    renderEdges();
  }

  function clearWire() {
    state.connecting = null;
    dom.tempWire.setAttribute("d", "");
    dom.nodesLayer.querySelectorAll(".port-dot").forEach((d) => d.classList.remove("compatible", "incompatible"));
  }

  /* -------------------- Execution -------------------- */

  function scheduleAutoRun() {
    if (!dom.chkAutoRun.checked) return;
    clearTimeout(state.autoTimer);
    state.autoTimer = setTimeout(() => executeGraph(false, false), 320);
  }

  async function executeGraph(force = false, refreshExternal = false) {
    dom.btnRun.classList.add("is-busy");
    if (dom.btnRefreshLive) dom.btnRefreshLive.classList.add("is-busy");
    try {
      const resp = await api("/api/execute", {
        method: "POST",
        body: JSON.stringify({
          workflow: state.workflow,
          force_recompute: force,
          force_refresh_external: refreshExternal,
        }),
      });
      state.results = resp.results || {};
      state.telemetry = resp.telemetry || null;
      state.provenanceLedger = resp.provenance_ledger || [];
      state.referenceUtc = resp.reference_utc || null;

      // Update top scenario status dot from first ReleaseGate/OFP result
      const gate = Object.values(state.results).find((r) => r.node_type === "ReleaseGate");
      dom.hudReleaseDot.className = `hud-scenario-dot ${gate?.ui?.decision || ""}`;

      renderNodes();
      requestAnimationFrame(() => {
        renderEdges();
        renderInspector();
      });

      if (state.telemetry) {
        const t = state.telemetry;
        dom.telemetryPill.innerHTML = `
          <span class="tele-run">RUN ${t.executed_count}</span>
          <span>/</span>
          <span class="tele-cache">CACHE ${t.cached_count}</span>
          <span>·</span>
          <span>${t.total_ms}ms</span>
          <span>·</span>
          <span>#${esc(t.audit_hash.slice(0, 6))}</span>
        `;
        if (refreshExternal) {
          toast(`外部实况已刷新并重算完成 (${t.total_ms}ms)`, "success");
        } else if (t.cached_count > 0 && t.executed_count > 0) {
          toast(`Incremental run: ${t.cached_count} cached, ${t.executed_count} recomputed (${t.total_ms}ms)`, "success");
        }
      }
    } catch (err) {
      toast(err.message, "error", 5000);
    } finally {
      dom.btnRun.classList.remove("is-busy");
      if (dom.btnRefreshLive) dom.btnRefreshLive.classList.remove("is-busy");
    }
  }

  /* -------------------- Right Tabbed Inspector -------------------- */

  function renderInspector() {
    const node = state.workflow.nodes.find((n) => n.id === state.selectedNodeId);
    const schema = node ? state.schemas[node.type] : null;
    if (!node || !schema) {
      dom.inspTitle.textContent = "未选中节点";
      dom.inspSub.textContent = "点击画布节点查看参数与遥测";
      dom.inspectorContent.innerHTML = `<div class="insp-card" style="color:var(--ink-3)">在画布中点击任意节点以配置参数、查看结构化输出或检视工程规范。</div>`;
      return;
    }

    const res = state.results[node.id];
    dom.inspTitle.textContent = schema.title;
    dom.inspSub.textContent = `${schema.subtitle} · ${schema.standard_ref}`;
    dom.inspectorContent.innerHTML = "";

    if (state.inspectorTab === "params") {
      if (!schema.params || schema.params.length === 0) {
        dom.inspectorContent.innerHTML = `<div class="insp-card" style="color:var(--ink-3)">该节点无可配置参数。</div>`;
        return;
      }
      for (const p of schema.params) {
        const val = node.params?.[p.name] ?? p.default;
        dom.inspectorContent.appendChild(buildInspectorControl(node, p, val));
      }
      return;
    }

    if (state.inspectorTab === "telemetry") {
      if (!res) {
        dom.inspectorContent.innerHTML = `<div class="insp-card" style="color:var(--ink-3)">尚未执行工作流。</div>`;
        return;
      }
      const metaCard = document.createElement("div");
      metaCard.className = "insp-card";
      metaCard.innerHTML = `
        <div class="insp-card-head">Execution Profile</div>
        <div class="strip-row"><span>STATUS</span><span>${res.status}</span></div>
        <div class="strip-row"><span>LATENCY</span><span>${res.duration_ms} ms</span></div>
        <div class="strip-row"><span>DIGEST</span><span>#${esc(res.signature)}</span></div>
      `;
      dom.inspectorContent.appendChild(metaCard);

      if (res.provenance) {
        const p = res.provenance;
        const ok = ["OK", "VALID"].includes(p.status);
        const provCard = document.createElement("div");
        provCard.className = "insp-card";
        provCard.innerHTML = `
          <div class="insp-card-head">Data Provenance & Version</div>
          <div class="strip-row"><span>PROVIDER</span><span class="strip-val" title="${esc(p.provider)}">${esc(p.provider)}</span></div>
          <div class="strip-row"><span>MODE</span><span class="strip-val">${esc(p.mode)}</span></div>
          <div class="strip-row"><span>STATUS</span><span class="tag-chip ${ok ? "ok" : "danger"}">${esc(p.status)}</span></div>
          ${p.observed_at_utc ? `<div class="strip-row"><span>OBSERVED</span><span class="strip-val" title="${esc(p.observed_at_utc)}">${esc(p.observed_at_utc)}</span></div>` : ""}
          ${p.fetched_at_utc ? `<div class="strip-row"><span>FETCHED</span><span class="strip-val" title="${esc(p.fetched_at_utc)}">${esc(p.fetched_at_utc)}</span></div>` : ""}
          <div class="strip-row"><span>VERSION</span><span class="strip-val" title="${esc(p.dataset_version || "-")}">${esc(p.dataset_version || "-")}</span></div>
          <div class="strip-row"><span>SHA256</span><span class="strip-val" title="${esc(p.content_sha256 || "-")}">${esc(p.content_sha256 || "-")}</span></div>
        `;
        dom.inspectorContent.appendChild(provCard);
      }

      if (res.node_type === "ReleaseGate" && res.ui?.checks) {
        const listCard = document.createElement("div");
        listCard.className = "insp-card";
        listCard.innerHTML = `<div class="insp-card-head">Compliance Audit Checks</div>` + res.ui.checks.map((c) => `
          <div style="padding:5px 0;border-bottom:1px solid var(--line-1)">
            <div style="display:flex;justify-content:space-between;font-weight:600;font-size:11px;color:${c.status === "FAIL" ? "var(--fail)" : c.status === "WARN" ? "var(--warn)" : "var(--go)"}">
              <span>${esc(c.code)} · ${esc(c.title)}</span><span>${c.status}</span>
            </div>
            <div style="font-size:11px;color:var(--ink-2);margin-top:2px">${esc(c.detail)}</div>
          </div>
        `).join("");
        dom.inspectorContent.appendChild(listCard);
      }

      const rawCard = document.createElement("div");
      rawCard.className = "insp-card";
      rawCard.innerHTML = `
        <div class="insp-card-head">Typed Output Payload</div>
        <pre class="json-box">${esc(JSON.stringify(res.outputs, null, 2))}</pre>
      `;
      dom.inspectorContent.appendChild(rawCard);
      return;
    }

    // Spec tab
    const notes = (schema.spec_notes || []).map((n) => `<li>${esc(n)}</li>`).join("");
    dom.inspectorContent.innerHTML = `
      <div class="insp-card">
        <div class="insp-card-head">Standard Reference</div>
        <div style="font-weight:600;color:var(--accent-hi);margin-bottom:5px">${esc(schema.standard_ref)}</div>
        <div style="color:var(--ink-2);font-size:11.5px">${esc(schema.description)}</div>
      </div>
      <div class="insp-card">
        <div class="insp-card-head">Engineering Model</div>
        <ol class="spec-list">${notes}</ol>
      </div>
      <div class="insp-card">
        <div class="insp-card-head">Plugin Module Path</div>
        <div class="code-path">${esc(schema.source_path)}</div>
      </div>
    `;
  }

  function buildInspectorControl(node, p, val) {
    const wrap = document.createElement("div");
    wrap.className = p.type === "boolean" ? "prop-group inline" : "prop-group";
    wrap.innerHTML = `<label class="prop-label"><span>${esc(p.label)}</span>${p.unit ? `<span class="prop-unit">${esc(p.unit)}</span>` : ""}</label>`;

    const setVal = (v) => {
      if (!node.params) node.params = {};
      node.params[p.name] = v;
      if (node.type === "MELDeviation") renderNodes();
      requestAnimationFrame(renderEdges);
      scheduleAutoRun();
    };

    if (p.type === "boolean") {
      const sw = document.createElement("label");
      sw.className = "switch";
      const inp = document.createElement("input");
      inp.type = "checkbox";
      inp.checked = Boolean(val);
      inp.addEventListener("change", () => setVal(inp.checked));
      sw.appendChild(inp);
      sw.appendChild(Object.assign(document.createElement("span"), { className: "switch-track" }));
      wrap.appendChild(sw);
      return wrap;
    }

    if (p.type === "select") {
      const sel = document.createElement("select");
      sel.className = "field-select";
      for (const opt of p.options || []) {
        const o = document.createElement("option");
        o.value = opt.value;
        o.textContent = opt.label;
        if (String(opt.value) === String(val)) o.selected = true;
        sel.appendChild(o);
      }
      sel.addEventListener("change", () => setVal(sel.value));
      wrap.appendChild(sel);
      return wrap;
    }

    if (p.type === "textarea") {
      const ta = document.createElement("textarea");
      ta.className = "field-textarea";
      ta.value = String(val ?? "");
      ta.addEventListener("input", () => setVal(ta.value));
      wrap.appendChild(ta);
      return wrap;
    }

    const inp = document.createElement("input");
    inp.className = "field-input";
    inp.type = p.type === "number" ? "number" : "text";
    if (p.type === "number") {
      if (p.min !== undefined) inp.min = p.min;
      if (p.max !== undefined) inp.max = p.max;
      if (p.step !== undefined) inp.step = p.step;
    }
    inp.value = val ?? "";
    inp.addEventListener("input", () => {
      const parsed = p.type === "number" ? parseFloat(inp.value) : inp.value;
      if (p.type === "number" && Number.isNaN(parsed)) return;
      setVal(parsed);
    });
    wrap.appendChild(inp);
    return wrap;
  }

  /* -------------------- Full-Width OFP, NAVLOG & Provenance Modal -------------------- */

  function findOfpResult(preferredNodeId = null) {
    if (preferredNodeId && state.results[preferredNodeId]?.node_type === "OFPBuilder") {
      return state.results[preferredNodeId];
    }
    return Object.values(state.results).find((r) => r.node_type === "OFPBuilder") || null;
  }

  function openOfpModal(nodeId = null) {
    const res = findOfpResult(nodeId);
    if (!res?.ui) {
      toast("请先执行包含 OFP 放行单编译节点的工作流", "error");
      return;
    }
    state.activeOfpNodeId = res.node_id;
    renderOfpModalContent(res.ui);
    dom.ofpBackdrop.hidden = false;
  }

  function shortUtc(ts) {
    if (!ts) return "-";
    return String(ts).replace(/^\d{4}-/, "").replace(/:\d{2}Z$/, "Z");
  }

  function renderOfpModalContent(ofp) {
    dom.ofpModalBadge.className = `verdict-chip ${ofp.decision}`;
    dom.ofpModalBadge.textContent = ofp.decision;
    const altnLabel = ofp.altn2_icao ? `${ofp.altn_icao}/${ofp.altn2_icao}` : ofp.altn_icao;
    dom.ofpModalTitle.textContent = `${ofp.flight_no} · ${ofp.dep_icao} -> ${ofp.dest_icao} (ALTN ${altnLabel}) · ${ofp.aircraft_code}`;

    if (state.ofpViewMode === "raw") {
      dom.ofpModalBody.innerHTML = `<pre class="ofp-raw-pre">${esc(ofp.ofp_text)}</pre>`;
      return;
    }

    if (state.ofpViewMode === "provenance") {
      const ledger = ofp.provenance_ledger || state.provenanceLedger || [];
      const refUtc = ofp.reference_utc || state.referenceUtc || "-";
      const auditHash = ofp.audit_hash || state.telemetry?.audit_hash || "-";
      const liveAllowed = state.health?.allow_live_fetch !== false;

      const rows = ledger.map((item) => {
        const ok = ["OK", "VALID"].includes(item.status);
        const verFull = item.dataset_version || "-";
        const verShort = verFull.length > 20 ? `${verFull.slice(0, 12)}…${verFull.slice(-6)}` : verFull;
        return `
          <tr>
            <td><strong>${esc(item.title || item.node_id)}</strong></td>
            <td>${esc(item.provider)}</td>
            <td>${esc(item.mode)}</td>
            <td><span class="tag-chip ${ok ? "ok" : "danger"}">${esc(item.status)}</span></td>
            <td title="${esc(item.observed_at_utc || "-")}">${esc(shortUtc(item.observed_at_utc))}</td>
            <td title="${esc(item.fetched_at_utc || "-")}">${esc(shortUtc(item.fetched_at_utc))}</td>
            <td title="${esc(verFull)}">${esc(verShort)}</td>
            <td title="${esc(item.content_sha256 || "-")}">${esc((item.content_sha256 || "-").slice(0, 8))}</td>
            <td class="prov-detail-cell">${esc(item.detail || "-")}</td>
          </tr>`;
      }).join("");

      dom.ofpModalBody.innerHTML = `
        <div class="prov-toolbar">
          <div class="meta-ribbon" style="flex:1">
            <span>REF UTC: <strong>${esc(refUtc)}</strong></span>
            <span>AUDIT HASH: <strong>#${esc(auditHash)}</strong></span>
            <span>MANIFEST: <strong>#${esc((ofp.manifest_hash || "-").slice(0, 8))}</strong></span>
            <span>WIND SRC: <strong>${esc(ofp.wind_source || "-")}</strong></span>
          </div>
          <button id="btn-sync-airports" type="button" class="btn btn-secondary" ${liveAllowed ? "" : "disabled"}>同步 OurAirports 机场库</button>
        </div>
        <div class="table-scroll">
          <div class="insp-card-head">Full-Chain External & Dataset Provenance Ledger (Folded Into DAG Cache Signature)</div>
          <table class="prov-table">
            <thead>
              <tr>
                <th>NODE</th><th>PROVIDER</th><th>MODE</th><th>STATUS</th>
                <th>OBSERVED</th><th>FETCHED</th><th>VERSION</th><th>SHA256</th><th>DETAIL</th>
              </tr>
            </thead>
            <tbody>${rows || `<tr><td colspan="9" style="color:var(--ink-3)">暂无审计记录</td></tr>`}</tbody>
          </table>
        </div>
        <div class="prov-attrib">
          Data Attribution: METAR/TAF from NOAA/NWS Aviation Weather Center (Public Domain); Upper-Air GFS pressure-level winds &amp; OAT via Open-Meteo.com (CC BY 4.0); Aerodrome &amp; runway geometry from OurAirports (Public Domain). Reference engineering data only — not certified for operational air navigation or legal dispatch release.
        </div>
      `;

      const syncBtn = document.getElementById("btn-sync-airports");
      if (syncBtn && liveAllowed) {
        syncBtn.addEventListener("click", async () => {
          syncBtn.disabled = true;
          syncBtn.textContent = "同步中...";
          try {
            const r = await api("/api/data/sync/airports", { method: "POST", body: JSON.stringify({}) });
            toast(`OurAirports 同步完成 (${r.meta?.airport_count || 0} 机场 · ${r.meta?.dataset_version})`, "success", 3600);
            await loadSchemas(true);
            await executeGraph(true, false);
            const updated = findOfpResult(state.activeOfpNodeId);
            if (updated?.ui) renderOfpModalContent(updated.ui);
          } catch (err) {
            toast(err.message, "error", 4500);
            syncBtn.disabled = false;
            syncBtn.textContent = "同步 OurAirports 机场库";
          }
        });
      }
      return;
    }

    const eh = Math.floor(ofp.eet_min / 60);
    const em = ofp.eet_min % 60;
    const navRows = (ofp.navlog || []).map((lg) => {
      const ch = Math.floor(lg.cum_min / 60);
      const cm = lg.cum_min % 60;
      return `
        <tr>
          <td><strong>${esc(lg.fix)}</strong></td>
          <td>${esc(lg.airway)}</td>
          <td>FL${String(lg.fl).padStart(3, "0")}</td>
          <td>${String(lg.trk).padStart(3, "0")}°</td>
          <td>${lg.wind_comp >= 0 ? "+" : ""}${lg.wind_comp}kt</td>
          <td>${lg.tas}</td>
          <td>${lg.gs}</td>
          <td>${lg.leg_nm.toFixed(1)}</td>
          <td>${lg.rem_nm.toFixed(1)}</td>
          <td>${lg.leg_min}m</td>
          <td>${String(ch).padStart(2, "0")}:${String(cm).padStart(2, "0")}</td>
          <td>${lg.leg_burn_kg}</td>
          <td><strong>${lg.efob_kg}</strong></td>
        </tr>`;
    }).join("");

    const auditCards = (ofp.checks || []).map((c) => `
      <div class="audit-item ${c.status}">
        <div style="display:flex;justify-content:space-between;font-family:var(--mono);font-size:10.5px;font-weight:700">
          <span>${esc(c.code)} · ${esc(c.title)}</span><span>${c.status}</span>
        </div>
        <div style="font-size:11px;color:var(--ink-2);margin-top:3px">${esc(c.detail)}</div>
      </div>
    `).join("");

    dom.ofpModalBody.innerHTML = `
      <div class="meta-ribbon">
        <span>REF UTC: <strong>${esc(ofp.reference_utc || ofp.generated_utc || "-")}</strong></span>
        <span>FUEL ALTN: <strong>${esc(ofp.governing_altn_icao || ofp.altn_icao)}</strong></span>
        <span>WIND SRC: <strong>${esc(ofp.wind_source || "-")}</strong></span>
        <span>MANIFEST: <strong>#${esc((ofp.manifest_hash || "-").slice(0, 8))}</strong></span>
        <span>AUDIT: <strong>#${esc((ofp.audit_hash || state.telemetry?.audit_hash || "-").slice(0, 8))}</strong></span>
      </div>
      <div class="summary-strip">
        <div class="summary-box"><div class="kpi-k">CRUISE</div><div class="kpi-v">FL${ofp.effective_fl} / M${ofp.cruise_mach.toFixed(2)}</div></div>
        <div class="summary-box"><div class="kpi-k">EET</div><div class="kpi-v">${String(eh).padStart(2, "0")}:${String(em).padStart(2, "0")}</div></div>
        <div class="summary-box"><div class="kpi-k">BLOCK FUEL</div><div class="kpi-v">${ofp.block_fuel_kg} kg</div></div>
        <div class="summary-box"><div class="kpi-k">TRIP FUEL</div><div class="kpi-v">${ofp.trip_fuel_kg} kg</div></div>
        <div class="summary-box"><div class="kpi-k">TOW CG / TRIM</div><div class="kpi-v">${ofp.tow_mac}% / ${ofp.stab_trim_units}U</div></div>
        <div class="summary-box"><div class="kpi-k">UNDERLOAD</div><div class="kpi-v">${ofp.underload_kg >= 0 ? "+" : ""}${ofp.underload_kg} kg</div></div>
      </div>
      <div>
        <div class="insp-card-head">Navigation Log (Multi-Leg Spherical NAVLOG & EFOB)</div>
        <table class="navlog-table">
          <thead>
            <tr><th>FIX</th><th>AWY</th><th>FL</th><th>TRK</th><th>WIND</th><th>TAS</th><th>GS</th><th>DIST</th><th>REM</th><th>ETE</th><th>CUM</th><th>BURN</th><th>EFOB(kg)</th></tr>
          </thead>
          <tbody>${navRows}</tbody>
        </table>
      </div>
      <div>
        <div class="insp-card-head">Regulatory & Operational Release Audit (${esc(ofp.verdict)})</div>
        <div class="audit-grid">${auditCards}</div>
      </div>
    `;
  }

  /* -------------------- Command Palette -------------------- */

  function openPalette(stagePos = null) {
    state.paletteStagePos = stagePos;
    dom.paletteInput.value = "";
    renderPaletteItems("");
    dom.paletteBackdrop.hidden = false;
    dom.paletteInput.focus();
  }

  function renderPaletteItems(query) {
    const q = query.trim().toLowerCase();
    const matches = state.schemaList.filter((s) =>
      `${s.title} ${s.subtitle} ${s.node_type} ${s.category}`.toLowerCase().includes(q)
    );
    dom.paletteList.innerHTML = "";
    for (const s of matches) {
      const btn = document.createElement("button");
      btn.type = "button";
      btn.className = "palette-row";
      btn.innerHTML = `
        <div>
          <div style="font-weight:600;font-size:12.5px">${esc(s.title)}</div>
          <div style="font-family:var(--mono);font-size:10px;color:var(--ink-3)">${esc(s.subtitle)} · ${esc(s.standard_ref)}</div>
        </div>
        <span class="mono-chip">${esc(s.category)}</span>
      `;
      btn.addEventListener("click", () => {
        dom.paletteBackdrop.hidden = true;
        addNode(s.node_type, state.paletteStagePos);
      });
      dom.paletteList.appendChild(btn);
    }
  }

  /* -------------------- View, Layout & Audit Bundle -------------------- */

  function fitView() {
    const cards = Array.from(dom.nodesLayer.querySelectorAll(".node-card"));
    if (!cards.length) return;
    let minX = Infinity, minY = Infinity, maxX = -Infinity, maxY = -Infinity;
    for (const c of cards) {
      const n = state.workflow.nodes.find((x) => x.id === c.dataset.nodeId);
      if (!n) continue;
      minX = Math.min(minX, n.position.x);
      minY = Math.min(minY, n.position.y);
      maxX = Math.max(maxX, n.position.x + (c.offsetWidth || 268));
      maxY = Math.max(maxY, n.position.y + (c.offsetHeight || 200));
    }
    const r = dom.viewport.getBoundingClientRect();
    const padX = 34, padTop = 52, padBot = 58;
    const availW = Math.max(r.width - padX * 2, 160);
    const availH = Math.max(r.height - padTop - padBot, 160);
    const zoom = Math.min(0.95, Math.max(0.18, Math.min(availW / Math.max(maxX - minX, 1), availH / Math.max(maxY - minY, 1))));
    state.view.zoom = zoom;
    state.view.x = Math.round(padX + (availW - (maxX - minX) * zoom) / 2 - minX * zoom);
    state.view.y = Math.round(padTop + (availH - (maxY - minY) * zoom) / 2 - minY * zoom);
    applyTransform();
    renderEdges();
  }

  async function runAutoLayout() {
    try {
      const positions = await api("/api/layout", {
        method: "POST",
        body: JSON.stringify({ nodes: state.workflow.nodes, edges: state.workflow.edges }),
      });
      for (const n of state.workflow.nodes) {
        if (positions[n.id]) n.position = positions[n.id];
      }
      renderNodes();
      requestAnimationFrame(() => requestAnimationFrame(fitView));
      toast("拓扑层级自动排版完成", "success", 2000);
    } catch (err) {
      toast(err.message, "error");
    }
  }

  function exportAuditBundle() {
    const ofp = findOfpResult(state.activeOfpNodeId);
    const bundle = {
      schema: "aeroflow-dispatch-audit/1.1",
      exported_utc: new Date().toISOString(),
      reference_utc: state.referenceUtc,
      audit_hash: state.telemetry?.audit_hash || "UNEXECUTED",
      provenance_ledger: state.provenanceLedger,
      workflow: state.workflow,
      ofp_release: ofp?.ui || null,
    };
    const blob = new Blob([JSON.stringify(bundle, null, 2)], { type: "application/json" });
    const url = URL.createObjectURL(blob);
    const a = document.createElement("a");
    a.href = url;
    a.download = `${(ofp?.ui?.flight_no || "aeroflow").replace(/[^a-zA-Z0-9_-]/g, "_")}_audit.json`;
    a.click();
    URL.revokeObjectURL(url);
    toast("已导出放行审计包 (.json)", "success");
  }

  function importFile(file) {
    if (!file) return;
    const reader = new FileReader();
    reader.onload = async () => {
      try {
        const parsed = JSON.parse(String(reader.result));
        const wf = parsed.workflow || parsed;
        if (!Array.isArray(wf.nodes) || !Array.isArray(wf.edges)) throw new Error("Invalid workflow JSON");
        setWorkflow(wf);
        await executeGraph(true, false);
        requestAnimationFrame(() => requestAnimationFrame(fitView));
        toast("已从快照复现完整签派工作流", "success");
      } catch (err) {
        toast(`Import failed: ${err.message}`, "error");
      }
    };
    reader.readAsText(file, "utf-8");
  }

  /* -------------------- Events -------------------- */

  function bindEvents() {
    dom.workflowSelect.addEventListener("change", () => {
      if (dom.workflowSelect.value) loadWorkflowById(dom.workflowSelect.value).catch((e) => toast(e.message, "error"));
    });
    dom.btnRun.addEventListener("click", () => executeGraph(false, false));
    dom.btnForceRun.addEventListener("click", () => executeGraph(true, false));
    if (dom.btnRefreshLive) {
      dom.btnRefreshLive.addEventListener("click", () => executeGraph(false, true));
    }
    dom.btnOpenOfp.addEventListener("click", () => openOfpModal());
    dom.btnAutoLayout.addEventListener("click", runAutoLayout);
    dom.btnExport.addEventListener("click", exportAuditBundle);
    dom.btnImport.addEventListener("click", () => dom.fileImportInput.click());
    dom.fileImportInput.addEventListener("change", (e) => {
      importFile(e.target.files?.[0]);
      e.target.value = "";
    });
    dom.btnReload.addEventListener("click", async () => {
      await loadSchemas(true);
      renderNodes();
      requestAnimationFrame(renderEdges);
      toast(`Reloaded ${state.schemaList.length} node plugins`, "success");
    });
    dom.btnToggleInspector.addEventListener("click", () => {
      state.inspectorOpen = !state.inspectorOpen;
      dom.inspector.classList.toggle("is-hidden", !state.inspectorOpen);
      dom.btnToggleInspector.classList.toggle("is-active", state.inspectorOpen);
      requestAnimationFrame(renderEdges);
    });
    dom.moduleSearch.addEventListener("input", renderModuleRail);

    // Auth modal submission
    if (dom.authForm) {
      dom.authForm.addEventListener("submit", async (e) => {
        e.preventDefault();
        const key = dom.authKeyInput.value.trim();
        if (!key) return;
        state.apiKey = key;
        sessionStorage.setItem("aeroflow_api_key", key);
        dom.authError.hidden = true;
        try {
          await bootstrapWorkspace();
          dom.authBackdrop.hidden = true;
          dom.authKeyInput.value = "";
          toast("API 鉴权通过", "success");
        } catch (err) {
          // 401 handler already re-opens modal with message
        }
      });
    }

    // Inspector tabs
    document.querySelectorAll(".insp-tab").forEach((btn) => {
      btn.addEventListener("click", () => {
        state.inspectorTab = btn.dataset.tab;
        document.querySelectorAll(".insp-tab").forEach((b) => {
          const active = b.dataset.tab === state.inspectorTab;
          b.classList.toggle("is-active", active);
          b.setAttribute("aria-selected", String(active));
        });
        renderInspector();
      });
    });

    // OFP modal controls
    document.querySelectorAll(".ofp-tab").forEach((btn) => {
      btn.addEventListener("click", () => {
        state.ofpViewMode = btn.dataset.view;
        document.querySelectorAll(".ofp-tab").forEach((b) => b.classList.toggle("is-active", b.dataset.view === state.ofpViewMode));
        const res = findOfpResult(state.activeOfpNodeId);
        if (res?.ui) renderOfpModalContent(res.ui);
      });
    });
    dom.btnCopyOfp.addEventListener("click", () => {
      const res = findOfpResult(state.activeOfpNodeId);
      if (res?.ui?.ofp_text) {
        navigator.clipboard?.writeText(res.ui.ofp_text).then(() => toast("OFP 已复制", "success"));
      }
    });
    dom.btnExportOfp.addEventListener("click", exportAuditBundle);
    dom.btnCloseOfp.addEventListener("click", () => (dom.ofpBackdrop.hidden = true));
    dom.ofpBackdrop.addEventListener("click", (e) => {
      if (e.target === dom.ofpBackdrop) dom.ofpBackdrop.hidden = true;
    });

    // Command palette
    dom.btnPalette.addEventListener("click", () => openPalette(null));
    dom.paletteInput.addEventListener("input", () => renderPaletteItems(dom.paletteInput.value));
    dom.paletteBackdrop.addEventListener("click", (e) => {
      if (e.target === dom.paletteBackdrop) dom.paletteBackdrop.hidden = true;
    });

    // Canvas controls
    dom.btnZoomIn.addEventListener("click", () => zoomCenter(1.15));
    dom.btnZoomOut.addEventListener("click", () => zoomCenter(0.87));
    dom.btnFit.addEventListener("click", fitView);
    dom.btnClearCache.addEventListener("click", async () => {
      await api("/api/cache/clear", { method: "POST" });
      toast("Execution cache cleared", "info");
    });

    // Drag & drop audit replay
    dom.viewport.addEventListener("dragover", (e) => e.preventDefault());
    dom.viewport.addEventListener("drop", (e) => {
      e.preventDefault();
      const f = e.dataTransfer?.files?.[0];
      if (f && f.name.endsWith(".json")) importFile(f);
    });

    // Canvas pan & double-click palette
    dom.viewport.addEventListener("mousedown", (e) => {
      if (e.target.closest(".node-card")) return;
      if (e.button !== 0 && e.button !== 1) return;
      state.panning = { sx: e.clientX, sy: e.clientY, ox: state.view.x, oy: state.view.y };
      dom.viewport.classList.add("is-panning");
    });
    dom.viewport.addEventListener("dblclick", (e) => {
      if (e.target.closest(".node-card")) return;
      const pt = screenToStage(e.clientX, e.clientY);
      openPalette({ x: Math.round(pt.x), y: Math.round(pt.y) });
    });

    dom.viewport.addEventListener("wheel", (e) => {
      e.preventDefault();
      const factor = e.deltaY < 0 ? 1.09 : 0.92;
      const r = dom.viewport.getBoundingClientRect();
      const mx = e.clientX - r.left;
      const my = e.clientY - r.top;
      const nz = Math.min(1.6, Math.max(0.18, state.view.zoom * factor));
      const ratio = nz / state.view.zoom;
      state.view.x = mx - (mx - state.view.x) * ratio;
      state.view.y = my - (my - state.view.y) * ratio;
      state.view.zoom = nz;
      applyTransform();
    }, { passive: false });

    window.addEventListener("mousemove", (e) => {
      if (state.panning) {
        state.view.x = state.panning.ox + (e.clientX - state.panning.sx);
        state.view.y = state.panning.oy + (e.clientY - state.panning.sy);
        applyTransform();
      } else if (state.draggingNode) {
        const pt = screenToStage(e.clientX, e.clientY);
        const nx = Math.round(pt.x - state.draggingNode.ox);
        const ny = Math.round(pt.y - state.draggingNode.oy);
        const node = state.workflow.nodes.find((n) => n.id === state.draggingNode.nodeId);
        if (node) {
          node.position.x = nx;
          node.position.y = ny;
          state.draggingNode.el.style.left = `${nx}px`;
          state.draggingNode.el.style.top = `${ny}px`;
          renderEdges();
        }
      } else if (state.connecting) {
        const pt = screenToStage(e.clientX, e.clientY);
        dom.tempWire.setAttribute("d", bezier(state.connecting.sx, state.connecting.sy, pt.x, pt.y));
      }
    });

    window.addEventListener("mouseup", () => {
      if (state.panning) {
        state.panning = null;
        dom.viewport.classList.remove("is-panning");
      }
      state.draggingNode = null;
      if (state.connecting) clearWire();
    });

    window.addEventListener("keydown", (e) => {
      const tag = document.activeElement?.tagName;
      const editing = tag === "INPUT" || tag === "TEXTAREA" || tag === "SELECT";
      if ((e.ctrlKey || e.metaKey) && e.key.toLowerCase() === "k") {
        e.preventDefault();
        openPalette(null);
        return;
      }
      if ((e.ctrlKey || e.metaKey) && e.key === "Enter") {
        e.preventDefault();
        executeGraph(false);
        return;
      }
      if (e.key === "Escape") {
        dom.paletteBackdrop.hidden = true;
        dom.ofpBackdrop.hidden = true;
        clearWire();
        return;
      }
      if (!editing && e.key.toLowerCase() === "f") {
        fitView();
        return;
      }
      if (!editing && (e.key === "Delete" || e.key === "Backspace") && state.selectedNodeId) {
        removeNode(state.selectedNodeId);
      }
    });

    window.addEventListener("resize", () => renderEdges());
  }

  function zoomCenter(factor) {
    const r = dom.viewport.getBoundingClientRect();
    const cx = r.width / 2, cy = r.height / 2;
    const nz = Math.min(1.6, Math.max(0.18, state.view.zoom * factor));
    const ratio = nz / state.view.zoom;
    state.view.x = cx - (cx - state.view.x) * ratio;
    state.view.y = cy - (cy - state.view.y) * ratio;
    state.view.zoom = nz;
    applyTransform();
  }

  init();
})();
