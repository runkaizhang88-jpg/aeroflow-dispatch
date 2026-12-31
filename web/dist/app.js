"use strict";
(() => {
  // src/sse.ts
  function parseSseChunks(buffer) {
    const normalized = buffer.replace(/\r\n/g, "\n");
    const blocks = normalized.split("\n\n");
    const remainder = blocks.pop() ?? "";
    const events = [];
    for (const block of blocks) {
      const dataLines = [];
      for (const rawLine of block.split("\n")) {
        if (rawLine.startsWith("data:")) {
          dataLines.push(rawLine.slice(5).trimStart());
        }
      }
      if (dataLines.length === 0) continue;
      const jsonStr = dataLines.join("\n").trim();
      if (!jsonStr) continue;
      try {
        const parsed = JSON.parse(jsonStr);
        if (parsed && typeof parsed.event === "string") {
          events.push(parsed);
        }
      } catch {
      }
    }
    return { events, remainder };
  }
  function rankNodeSchemas(schemas, query) {
    const q = query.trim().toLowerCase();
    if (!q) return [...schemas];
    const tokens = q.split(/\s+/).filter(Boolean);
    const scored = [];
    for (const s of schemas) {
      const typeL = s.node_type.toLowerCase();
      const titleL = s.title.toLowerCase();
      const subL = s.subtitle.toLowerCase();
      const catL = s.category.toLowerCase();
      const hay = `${typeL} ${titleL} ${subL} ${catL} ${(s.standard_ref || "").toLowerCase()}`;
      if (!tokens.every((t) => hay.includes(t))) continue;
      let score = 0;
      if (typeL === q || titleL === q) score += 100;
      else if (typeL.startsWith(q) || titleL.startsWith(q)) score += 60;
      else if (typeL.includes(q) || titleL.includes(q)) score += 35;
      if (catL.includes(q)) score += 15;
      if (subL.includes(q)) score += 10;
      scored.push({ score, schema: s });
    }
    scored.sort((a, b) => b.score - a.score || a.schema.node_type.localeCompare(b.schema.node_type));
    return scored.map((x) => x.schema);
  }

  // src/state.ts
  var state = {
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
    principal: null,
    apiKey: (typeof sessionStorage !== "undefined" ? sessionStorage.getItem("aeroflow_api_key") : "") || "",
    selectedNodeId: null,
    inspectorTab: "params",
    inspectorOpen: true,
    ofpViewMode: "structured",
    activeOfpNodeId: null,
    releasesViewTab: "releases",
    selectedReleaseId: null,
    view: { x: 40, y: 60, zoom: 0.72 },
    connecting: null,
    panning: null,
    draggingNode: null,
    paletteStagePos: null,
    autoTimer: null
  };
  function reqEl(id) {
    const el = document.getElementById(id);
    if (!el) throw new Error(`Missing required DOM element #${id}`);
    return el;
  }
  var _dom = null;
  function getDom() {
    if (!_dom) {
      _dom = {
        brandVer: reqEl("brand-ver"),
        workflowSelect: reqEl("workflow-select"),
        btnRun: reqEl("btn-run"),
        btnForceRun: reqEl("btn-force-run"),
        btnRefreshLive: reqEl("btn-refresh-live"),
        chkAutoRun: reqEl("chk-auto-run"),
        btnOpenOccDesk: reqEl("btn-open-occ-desk"),
        btnOpenOfp: reqEl("btn-open-ofp"),
        btnOpenReleases: reqEl("btn-open-releases"),
        telemetryPill: reqEl("telemetry-pill"),
        rbacBadge: reqEl("rbac-badge"),
        btnAutoLayout: reqEl("btn-auto-layout"),
        btnImport: reqEl("btn-import"),
        btnExport: reqEl("btn-export"),
        btnReload: reqEl("btn-reload"),
        btnToggleInspector: reqEl("btn-toggle-inspector"),
        fileImportInput: reqEl("file-import-input"),
        moduleCount: reqEl("module-count"),
        moduleSearch: reqEl("module-search"),
        moduleList: reqEl("module-list"),
        viewport: reqEl("canvas-viewport"),
        stage: reqEl("canvas-stage"),
        edgesGroup: reqEl("edges-group"),
        tempWire: reqEl("temp-wire"),
        nodesLayer: reqEl("nodes-layer"),
        hudReleaseDot: reqEl("hud-release-dot"),
        hudScenarioName: reqEl("hud-scenario-name"),
        btnZoomOut: reqEl("btn-zoom-out"),
        btnZoomIn: reqEl("btn-zoom-in"),
        zoomReadout: reqEl("zoom-readout"),
        btnFit: reqEl("btn-fit"),
        btnClearCache: reqEl("btn-clear-cache"),
        btnPalette: reqEl("btn-palette"),
        socketLegend: reqEl("socket-legend"),
        toastStack: reqEl("toast-stack"),
        inspector: reqEl("inspector"),
        inspTitle: reqEl("insp-title"),
        inspSub: reqEl("insp-sub"),
        inspectorContent: reqEl("inspector-content"),
        paletteBackdrop: reqEl("palette-backdrop"),
        paletteInput: reqEl("palette-input"),
        paletteList: reqEl("palette-list"),
        occDeskBackdrop: reqEl("occ-desk-backdrop"),
        occDeskBody: reqEl("occ-desk-body"),
        btnRefreshOccDesk: reqEl("btn-refresh-occ-desk"),
        btnCloseOccDesk: reqEl("btn-close-occ-desk"),
        ofpBackdrop: reqEl("ofp-backdrop"),
        ofpModalBadge: reqEl("ofp-modal-badge"),
        ofpModalTitle: reqEl("ofp-modal-title"),
        ofpModalBody: reqEl("ofp-modal-body"),
        btnSaveRelease: reqEl("btn-save-release"),
        btnCopyOfp: reqEl("btn-copy-ofp"),
        btnExportOfp: reqEl("btn-export-ofp"),
        btnCloseOfp: reqEl("btn-close-ofp"),
        releasesBackdrop: reqEl("releases-backdrop"),
        releasesModalBody: reqEl("releases-modal-body"),
        btnRefreshReleases: reqEl("btn-refresh-releases"),
        btnCloseReleases: reqEl("btn-close-releases"),
        authBackdrop: reqEl("auth-backdrop"),
        authForm: reqEl("auth-form"),
        authUserInput: reqEl("auth-user-input"),
        authPassInput: reqEl("auth-pass-input"),
        authKeyInput: reqEl("auth-key-input"),
        authError: reqEl("auth-error"),
        btnCancelAuth: reqEl("btn-cancel-auth")
      };
    }
    return _dom;
  }
  function esc(val) {
    return String(val ?? "").replace(/&/g, "&amp;").replace(/</g, "&lt;").replace(/>/g, "&gt;").replace(/"/g, "&quot;").replace(/'/g, "&#39;");
  }
  var SAFE_CSS_COLOR_RE = /^(#[0-9a-fA-F]{3,8}|var\(--[a-zA-Z0-9-]+\)|rgba?\(\s*\d{1,3}\s*,\s*\d{1,3}\s*,\s*\d{1,3}(?:\s*,\s*(?:0|1|0?\.\d+))?\s*\))$/;
  function safeCssColor(val, fallback = "#38bdf8") {
    const s = String(val ?? "").trim();
    return SAFE_CSS_COLOR_RE.test(s) ? s : fallback;
  }
  function toast(msg, kind = "info", ttl = 2800) {
    const el = document.createElement("div");
    el.className = `toast ${kind}`;
    el.textContent = msg;
    getDom().toastStack.appendChild(el);
    window.setTimeout(() => {
      el.style.opacity = "0";
      el.style.transition = "opacity 0.2s ease";
      window.setTimeout(() => el.remove(), 220);
    }, ttl);
  }
  function shortUtc(ts) {
    if (!ts) return "-";
    return String(ts).replace(/^\d{4}-/, "").replace(/:\d{2}Z$/, "Z");
  }
  function uid(prefix = "n") {
    return `${prefix}_${Math.random().toString(36).slice(2, 8)}`;
  }
  function findOfpResult(preferredNodeId = null) {
    if (preferredNodeId && state.results[preferredNodeId]?.node_type === "OFPBuilder") {
      return state.results[preferredNodeId];
    }
    return Object.values(state.results).find((r) => r.node_type === "OFPBuilder") || null;
  }
  function showAuthModal(msg = "", allowCancel = false) {
    const dom = getDom();
    if (msg) {
      dom.authError.textContent = msg;
      dom.authError.hidden = false;
    } else {
      dom.authError.hidden = true;
    }
    dom.btnCancelAuth.hidden = !allowCancel;
    dom.authBackdrop.hidden = false;
    dom.authKeyInput.focus();
  }

  // src/api.ts
  async function apiRequest(path, opts = {}) {
    const headers = {
      "Content-Type": "application/json",
      ...opts.headers || {}
    };
    if (state.apiKey) {
      headers["Authorization"] = `Bearer ${state.apiKey}`;
    }
    const resp = await fetch(path, { ...opts, headers });
    const data = await resp.json().catch(() => ({}));
    if (resp.status === 401) {
      state.apiKey = "";
      sessionStorage.removeItem("aeroflow_api_key");
      showAuthModal(String(data.detail || "API Key / RBAC \u4EE4\u724C\u9A8C\u8BC1\u5931\u8D25\uFF0C\u8BF7\u91CD\u65B0\u8F93\u5165\u3002"), false);
      throw new Error(String(data.detail || "Unauthorized (401)"));
    }
    if (!resp.ok) {
      throw new Error(String(data.detail || `HTTP ${resp.status}`));
    }
    return data;
  }
  async function fetchHealth() {
    const resp = await fetch("/api/health");
    return await resp.json();
  }
  async function fetchPrincipal() {
    return apiRequest("/api/auth/me");
  }
  async function loginWithPasswordApi(userId, password) {
    const resp = await fetch("/api/auth/login", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ user_id: userId, password })
    });
    const data = await resp.json().catch(() => ({}));
    if (!resp.ok) {
      throw new Error(String(data.detail || `Login failed (HTTP ${resp.status})`));
    }
    return data;
  }
  async function fetchSchemas(reload = false) {
    return reload ? apiRequest("/api/nodes/reload", { method: "POST" }) : apiRequest("/api/nodes");
  }
  async function fetchWorkflowList() {
    return apiRequest("/api/workflows");
  }
  async function fetchWorkflowById(id) {
    return apiRequest(`/api/workflows/${encodeURIComponent(id)}`);
  }
  async function executeWorkflowApi(workflow, forceRecompute = false, forceRefreshExternal = false) {
    return apiRequest("/api/execute", {
      method: "POST",
      body: JSON.stringify({
        workflow,
        force_recompute: forceRecompute,
        force_refresh_external: forceRefreshExternal
      })
    });
  }
  async function executeWorkflowStreamApi(workflow, forceRecompute = false, forceRefreshExternal = false, onEvent, signal) {
    const headers = {
      "Content-Type": "application/json",
      Accept: "text/event-stream"
    };
    if (state.apiKey) {
      headers["Authorization"] = `Bearer ${state.apiKey}`;
    }
    const resp = await fetch("/api/execute/stream", {
      method: "POST",
      headers,
      signal,
      body: JSON.stringify({
        workflow,
        force_recompute: forceRecompute,
        force_refresh_external: forceRefreshExternal
      })
    });
    if (resp.status === 401) {
      const data = await resp.json().catch(() => ({}));
      state.apiKey = "";
      sessionStorage.removeItem("aeroflow_api_key");
      showAuthModal(String(data.detail || "API Key / RBAC \u4EE4\u724C\u9A8C\u8BC1\u5931\u8D25\uFF0C\u8BF7\u91CD\u65B0\u8F93\u5165\u3002"), false);
      throw new Error(String(data.detail || "Unauthorized (401)"));
    }
    if (resp.status === 404 || !resp.body) {
      return executeWorkflowApi(workflow, forceRecompute, forceRefreshExternal);
    }
    if (!resp.ok) {
      const data = await resp.json().catch(() => ({}));
      throw new Error(String(data.detail || `HTTP ${resp.status}`));
    }
    const reader = resp.body.getReader();
    const decoder = new TextDecoder("utf-8");
    let buffer = "";
    let finalResp = null;
    while (true) {
      const { value, done } = await reader.read();
      if (done) break;
      buffer += decoder.decode(value, { stream: true });
      const parsed = parseSseChunks(buffer);
      buffer = parsed.remainder;
      for (const ev of parsed.events) {
        onEvent?.(ev);
        if (ev.event === "error") {
          throw new Error(String(ev.detail || ev.error || "Stream execution failed"));
        }
        if (ev.event === "final" && ev.result) {
          finalResp = ev.result;
        }
      }
    }
    if (buffer.trim()) {
      const tail = parseSseChunks(buffer + "\n\n");
      for (const ev of tail.events) {
        onEvent?.(ev);
        if (ev.event === "error") {
          throw new Error(String(ev.detail || ev.error || "Stream execution failed"));
        }
        if (ev.event === "final" && ev.result) {
          finalResp = ev.result;
        }
      }
    }
    if (!finalResp) {
      throw new Error("Stream closed before receiving final execution result.");
    }
    return finalResp;
  }
  async function autoLayoutApi(nodes, edges) {
    return apiRequest("/api/layout", {
      method: "POST",
      body: JSON.stringify({ nodes, edges })
    });
  }
  async function clearCacheApi() {
    return apiRequest("/api/cache/clear", { method: "POST" });
  }
  async function syncAirportsApi() {
    return apiRequest("/api/data/sync/airports", { method: "POST", body: JSON.stringify({}) });
  }
  async function syncNavaidsApi() {
    return apiRequest("/api/data/sync/navaids", { method: "POST", body: JSON.stringify({}) });
  }
  async function fetchResilienceStatus() {
    return apiRequest("/api/resilience/status");
  }
  async function saveReleaseApi(payload) {
    return apiRequest("/api/releases", {
      method: "POST",
      body: JSON.stringify(payload)
    });
  }
  async function listReleasesApi(limit = 50) {
    return apiRequest(`/api/releases?limit=${limit}`);
  }
  async function getReleaseApi(releaseId) {
    return apiRequest(`/api/releases/${encodeURIComponent(releaseId)}`);
  }
  async function signoffReleaseApi(releaseId, payload) {
    return apiRequest(`/api/releases/${encodeURIComponent(releaseId)}/signoff`, {
      method: "POST",
      body: JSON.stringify(payload)
    });
  }
  async function listAuditEventsApi(limit = 80) {
    return apiRequest(`/api/audit/events?limit=${limit}`);
  }
  async function overrideReleaseCheckApi(releaseId, payload) {
    return apiRequest(`/api/releases/${encodeURIComponent(releaseId)}/override`, {
      method: "POST",
      body: JSON.stringify(payload)
    });
  }
  async function flightFollowingApi(releaseId, payload) {
    return apiRequest(`/api/releases/${encodeURIComponent(releaseId)}/flight-follow`, {
      method: "POST",
      body: JSON.stringify(payload)
    });
  }
  async function applyDcsLmcApi(payload) {
    return apiRequest("/api/occ/dcs/lmc", {
      method: "POST",
      body: JSON.stringify(payload)
    });
  }
  async function ingestAcarsOooiApi(payload) {
    return apiRequest("/api/occ/telemetry/oooi", {
      method: "POST",
      body: JSON.stringify(payload)
    });
  }
  async function fetchFleetTimelineApi(limit = 80) {
    return apiRequest(`/api/occ/fleet/timeline?limit=${encodeURIComponent(String(limit))}`);
  }
  async function computeBlastRadiusApi(payload) {
    return apiRequest("/api/occ/blast-radius", {
      method: "POST",
      body: JSON.stringify(payload)
    });
  }

  // src/context_menu.ts
  var activeMenu = null;
  function closeContextMenu() {
    if (activeMenu) {
      activeMenu.remove();
      activeMenu = null;
    }
  }
  function showContextMenu(clientX, clientY, items) {
    closeContextMenu();
    if (items.length === 0) return;
    const menu = document.createElement("div");
    menu.className = "ctx-menu";
    menu.setAttribute("role", "menu");
    for (const item of items) {
      if (item.dividerBefore) {
        const hr = document.createElement("div");
        hr.className = "ctx-sep";
        menu.appendChild(hr);
      }
      const btn = document.createElement("button");
      btn.type = "button";
      btn.className = `ctx-item${item.danger ? " is-danger" : ""}`;
      btn.setAttribute("role", "menuitem");
      const lbl = document.createElement("span");
      lbl.textContent = item.label;
      btn.appendChild(lbl);
      if (item.shortcut) {
        const sc = document.createElement("span");
        sc.className = "ctx-key";
        sc.textContent = item.shortcut;
        btn.appendChild(sc);
      }
      btn.addEventListener("click", (e) => {
        e.stopPropagation();
        closeContextMenu();
        item.onSelect();
      });
      menu.appendChild(btn);
    }
    document.body.appendChild(menu);
    activeMenu = menu;
    const rect = menu.getBoundingClientRect();
    const x = Math.min(clientX, Math.max(8, window.innerWidth - rect.width - 10));
    const y = Math.min(clientY, Math.max(8, window.innerHeight - rect.height - 10));
    menu.style.left = `${x}px`;
    menu.style.top = `${y}px`;
  }
  if (typeof window !== "undefined") {
    window.addEventListener("mousedown", (e) => {
      if (activeMenu && !activeMenu.contains(e.target)) {
        closeContextMenu();
      }
    });
    window.addEventListener("keydown", (e) => {
      if (e.key === "Escape") closeContextMenu();
    });
    window.addEventListener("blur", closeContextMenu);
  }

  // src/instruments.ts
  function renderInstrument(widget, ui, nodeId, callbacks) {
    const el = document.createElement("div");
    if (widget === "mel_status") {
      const active = Boolean(ui.active);
      const tags = (ui.tags || []).map((t) => `<span class="tag-chip ${active ? "" : "muted"}">${esc(t)}</span>`).join("");
      el.innerHTML = `<div class="tag-row">${tags}</div>`;
      return el;
    }
    if (widget === "wx_panel") {
      const meta = ui._meta || {};
      const status = String(meta.overall_status || "VALID");
      const srcLabel = meta.mode === "LIVE_NOAA" ? "LIVE \xB7 NOAA METAR+TAF" : "MANUAL METAR+TAF";
      const statusCls = status === "VALID" ? "ok" : "danger";
      const header = `
      <div class="wx-source-bar">
        <span>${esc(srcLabel)}</span>
        <span class="tag-chip ${statusCls}">${esc(status)}</span>
      </div>
    `;
      const rows = ["dep", "dest", "altn", "altn2", "to_altn"].map((k) => {
        const w = ui[k];
        if (!w) return "";
        if (!w.is_valid) {
          const errs = w.validation_errors || [];
          const reason = errs[0] || String(w.data_status || "INVALID");
          return `
          <div class="strip-row">
            <span><span class="strip-icao">${esc(w.icao)}</span> ${esc(w.role)}</span>
            <span class="tag-chip danger" title="${esc(reason)}">${esc(w.data_status)}</span>
          </div>`;
        }
        const vis = Number(w.eta_vis_m ?? w.vis_m ?? 9999);
        const ceilNum = Number(w.eta_ceiling_m ?? w.ceiling_m ?? 3e3);
        const ceil = ceilNum >= 3e3 ? "UNL" : `${ceilNum}m`;
        const wc = w.wind_components || {};
        const tafEval = w.taf_eval || {};
        const tafTag = tafEval.available && Number(tafEval.worst_vis_m ?? 9999) < Number(w.vis_m ?? 9999) ? `<span class="tag-chip" title="TAF ETA\xB11h window governs">TAF</span>` : "";
        const flag = w.eta_has_ts || w.has_thunderstorm ? `<span class="tag-chip danger">TS</span>` : w.eta_is_wet || w.is_wet_runway ? `<span class="tag-chip">WET</span>` : tafTag;
        return `
        <div class="strip-row">
          <span><span class="strip-icao">${esc(w.icao)}</span> ${esc(w.role)}</span>
          <span>${vis}m \xB7 ${ceil} \xB7 XW ${wc.peak_crosswind_kt ?? 0}kt</span>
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
      const sigCnt = Number(ui.sigmet_count || 0);
      const catRisk = String(ui.cat_risk || "LOW");
      const tropFl = Number(ui.avg_tropopause_fl || 380);
      const header = `
      <div class="wx-source-bar">
        <span>${isLive ? "LIVE \xB7 4D GFS 9-LVL" : "MANUAL PROFILE"} \xB7 TROP FL${tropFl}</span>
        <span class="tag-chip ${catRisk === "HIGH" ? "danger" : isLive ? "live" : "muted"}">CAT ${esc(catRisk)} \xB7 ${sigCnt} SIG</span>
      </div>
    `;
      const samples = ui.samples || [];
      const rows = samples.slice(0, 4).map((s) => {
        const dir = String(Math.round(Number(s.wind_dir_deg || 0))).padStart(3, "0");
        const spd = Math.round(Number(s.wind_speed_kt || 0));
        const comp = Math.round(Number(s.wind_comp_kt || 0));
        const oat = Number(s.oat_c || 0);
        return `
        <div class="strip-row">
          <span class="strip-icao">${esc(s.ident)}</span>
          <span>${dir}\xB0/${spd}kt (${comp >= 0 ? "+" : ""}${comp}kt)</span>
          <span>${oat >= 0 ? "+" : ""}${oat}\xB0C</span>
        </div>`;
      });
      el.innerHTML = header + rows.join("");
      return el;
    }
    if (widget === "notam_panel") {
      const dataStatus = String(ui.data_status || "VALID");
      const feedWarn = dataStatus !== "VALID" ? `<div class="verdict-bar NO-GO"><span>NOTAM FEED ${esc(dataStatus)}</span></div>` : "";
      const alerts = ui.alerts || [];
      const rows = alerts.slice(0, 3).map((a) => {
        const cls = a.severity === "CRITICAL" ? "danger" : a.severity === "HIGH" ? "" : "muted";
        return `
        <div class="strip-row">
          <span class="strip-icao">${esc(a.icao)}</span>
          <span class="tag-chip ${cls}" title="${esc(a.text)}">${esc(a.tag)}</span>
        </div>`;
      });
      el.innerHTML = feedWarn + (rows.join("") || `<div class="strip-row"><span>NO ACTIVE NOTAM</span></div>`);
      return el;
    }
    if (widget === "rwy_perf_panel") {
      const p = ui;
      const depRwycc = p.dep_rwycc ?? (p.dep_surface === "DRY" ? 6 : 5);
      const destRwycc = p.dest_rwycc ?? (p.dest_surface === "DRY" ? 6 : 5);
      const depSurfCls = depRwycc <= 2 ? "danger" : depRwycc <= 5 ? "" : "ok";
      const destSurfCls = destRwycc <= 2 ? "danger" : destRwycc <= 5 ? "" : "ok";
      const flapLbl = (p.selected_flap || "FLAP_5").replace("FLAP_", "FLAP ");
      const flxLbl = p.flex_temp_c !== void 0 && p.flex_temp_c !== null ? `FLX ${p.flex_temp_c}\xB0C` : "TOGA";
      const vStr = p.v1_kt ? `V1 ${p.v1_kt} \xB7 VR ${p.vr_kt} \xB7 V2 ${p.v2_kt} kt` : `2SEG ${p.est_2seg_grad_pct}%`;
      el.innerHTML = `
      <div class="rwy-perf-grid">
        <div class="strip-row">
          <span><span class="strip-icao">${esc(p.dep_icao)}</span> TORA ${p.dep_tora_m}m</span>
          <span>${esc(flapLbl)} \xB7 ${esc(flxLbl)}</span>
          <span class="tag-chip ${depSurfCls}">RWYCC ${depRwycc}</span>
        </div>
        <div class="strip-row">
          <span>V-SPEEDS</span>
          <span>${esc(vStr)}</span>
          <span class="tag-chip ${p.rwycc_prohibited ? "danger" : "ok"}">${p.rwycc_prohibited ? "PROHIBITED" : esc(p.to_limiting_factor)}</span>
        </div>
        <div class="strip-row">
          <span>TO LIMITS</span>
          <span>FLL ${p.fll_mtow_kg} \xB7 2SEG ${p.climb_2seg_mtow_kg}${p.vmbe_mtow_kg ? ` \xB7 VMBE ${p.vmbe_mtow_kg}` : ""}</span>
        </div>
        <div class="strip-row">
          <span><span class="strip-icao">${esc(p.dest_icao)}</span> LDA ${p.dest_lda_m}m</span>
          <span>REQ ${p.req_lda_m}m \xB7 DA ${p.dep_density_alt_ft}ft</span>
          <span class="tag-chip ${destSurfCls}">RWYCC ${destRwycc}</span>
        </div>
      </div>
    `;
      return el;
    }
    if (widget === "route_map") {
      el.innerHTML = buildRouteSvg(ui);
      return el;
    }
    if (widget === "fuel_bar") {
      const total = Math.max(Number(ui.block_fuel_kg || 1), 1);
      const segments = ui.segments || [];
      const segs = segments.filter((s) => s.kg > 0).map((s) => `<div style="width:${s.kg / total * 100}%;background:${s.color}" title="${esc(s.label)}: ${s.kg}kg"></div>`).join("");
      const cells = segments.map((s) => `<div class="fuel-cell"><span><i class="swatch" style="background:${s.color}"></i>${esc(s.label)}</span><strong>${s.kg}</strong></div>`).join("");
      const stepSave = Number(ui.step_climb_saving_kg || 0);
      const redispSave = Number(ui.redispatch_saved_kg || 0);
      const tnk = ui.tankering;
      const tnkSave = tnk?.recommended ? Math.round(Number(tnk.net_savings_usd || 0)) : 0;
      const optBadges = stepSave > 0 || redispSave > 0 || tnkSave > 0 ? `<div class="tag-row" style="margin-top:6px">
          ${stepSave > 0 ? `<span class="tag-chip ok">STEP -${stepSave}kg</span>` : ""}
          ${redispSave > 0 ? `<span class="tag-chip live">REDISP -${redispSave}kg</span>` : ""}
          ${tnkSave > 0 ? `<span class="tag-chip ok">TANKER +$${tnkSave}</span>` : ""}
        </div>` : "";
      el.innerHTML = `<div class="fuel-bar">${segs}</div><div class="fuel-ledger">${cells}</div>${optBadges}`;
      return el;
    }
    if (widget === "cg_envelope") {
      el.innerHTML = buildCgSvg(ui);
      return el;
    }
    if (widget === "compliance_matrix") {
      const checks = ui.checks || [];
      const decision = String(ui.decision || "NO-GO");
      const pills = checks.map((c) => `<div class="gate-pill ${esc(c.status)}" title="${esc(`${c.clause}: ${c.detail}`)}"><span>${esc(c.code)}</span><span>${esc(c.status)}</span></div>`).join("");
      el.innerHTML = `
      <div class="verdict-bar ${esc(decision)}">
        <span>${esc(ui.verdict)}</span>
      </div>
      <div class="gate-grid">${pills}</div>
    `;
      return el;
    }
    if (widget === "ofp_preview") {
      const decision = String(ui.decision || "NO-GO");
      el.innerHTML = `
      <div class="verdict-bar ${esc(decision)}" style="margin-bottom:0">
        <span>${esc(ui.flight_no)} \xB7 ${esc(ui.dep_icao)}-${esc(ui.dest_icao)}</span>
        <span>${esc(decision)}</span>
      </div>
      <button type="button" class="ofp-card-btn">\u6253\u5F00 OFP \xB7 2D \u822A\u56FE &amp; FPL</button>
    `;
      el.querySelector(".ofp-card-btn")?.addEventListener("click", (e) => {
        e.stopPropagation();
        callbacks.onOpenOfp(nodeId);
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
          <tr><td>FL / M</td><td>FL${a.effective_fl}</td><td>FL${b.effective_fl}</td><td>${f(Number(b.effective_fl) - Number(a.effective_fl), "")}</td></tr>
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
    if (widget === "flight_watch_panel") {
      const pct = Math.max(0, Math.min(100, Number(ui.progress_pct || 0)));
      const fuelState = String(ui.fuel_state || "NOMINAL");
      const overall = String(ui.overall_status || "NOMINAL");
      const stateCls = overall === "CRITICAL" ? "NO-GO" : overall === "WARN" ? "CAUTION" : "GO";
      const delta = Number(ui.fuel_delta_kg || 0);
      const estLdg = Number(ui.est_landing_fuel_kg || 0);
      const minLine = Number(ui.min_fuel_line_kg || 0);
      const resLine = Number(ui.final_reserve_kg || 0);
      const rdAct = String(ui.redispatch_action || "N/A");
      el.innerHTML = `
      <div class="verdict-bar ${stateCls}" style="margin-bottom:6px">
        <span>${esc(fuelState.replace(/_/g, " "))} \xB7 ${esc(ui.nearest_fix)} FL${esc(ui.current_fl)}</span>
        <span style="font-family:var(--mono)">${pct.toFixed(0)}%</span>
      </div>
      <div class="watch-progress-track">
        <div class="watch-progress-fill ${stateCls}" style="width:${pct.toFixed(1)}%"></div>
      </div>
      <div class="strip-row">
        <span>${esc(ui.dep_icao)} \u2192 ${esc(ui.dest_icao)}</span>
        <span>REM ${esc(ui.dist_to_dest_nm)}NM \xB7 ETE ${esc(ui.eta_remaining_min)}m</span>
      </div>
      <div class="strip-row">
        <span>EFOB \u0394 ${delta >= 0 ? "+" : ""}${delta}kg</span>
        <span>LDG ${estLdg} / MIN ${minLine} / RES ${resLine}kg</span>
      </div>
      ${rdAct !== "N/A" ? `<div class="strip-row"><span>REDISPATCH DP</span><span class="tag-chip">${esc(rdAct)}</span></div>` : ""}
      <div class="watch-note">${esc(ui.dest_status_note || "")}</div>
    `;
      return el;
    }
    if (widget === "divert_panel") {
      const action = String(ui.action || "CONTINUE");
      const bannerCls = action === "MAYDAY_NEAREST_SUITABLE" ? "NO-GO" : action === "DIVERT" ? "CAUTION" : "GO";
      const alts = ui.alternates || [];
      const rows = alts.slice(0, 4).map((a) => {
        const ok = Boolean(a.feasible);
        const tagCls = ok ? "ok" : "danger";
        const tagTxt = ok ? `${a.score}` : "NO";
        return `
          <tr>
            <td style="font-weight:700;color:${ok ? "var(--ink-1)" : "var(--ink-3)"}">${esc(a.icao)}</td>
            <td>${esc(a.dist_nm)}NM \xB7 ${esc(a.ete_min)}m</td>
            <td>${esc(a.pred_ldg_efob_kg)}kg</td>
            <td><span class="tag-chip ${tagCls}" title="${esc(a.disqualify_reason || a.wx_summary || "FEASIBLE")}">${esc(tagTxt)}</span></td>
          </tr>`;
      }).join("");
      el.innerHTML = `
      <div class="verdict-bar ${bannerCls}" style="margin-bottom:6px">
        <span>${esc(action === "DIVERT" ? `DIVERT \u2192 ${ui.recommended_icao || "-"}` : action.replace(/_/g, " "))}</span>
        <span style="font-family:var(--mono)">${esc(ui.feasible_count)}/${esc(ui.total_evaluated)} OK</span>
      </div>
      <table class="diff-table divert-table">
        <thead><tr><th>ICAO</th><th>DIST / ETE</th><th>LDG EFOB</th><th>SCORE</th></tr></thead>
        <tbody>${rows}</tbody>
      </table>
      <div class="diff-rec">${esc(ui.directive || "")}</div>
    `;
      return el;
    }
    return el;
  }
  function buildRouteSvg(ui) {
    const dep = ui.dep;
    const dest = ui.dest;
    const altn = ui.altn;
    const altn2 = ui.altn2;
    const fixes = ui.fixes || [];
    const etp = ui.etp;
    const hazards = ui.hazards;
    const rawPts = [dep, dest, altn, ...altn2 ? [altn2] : [], ...fixes];
    const rawLons = rawPts.map((p) => p.lon);
    const crossesDateLine = Math.max(...rawLons) - Math.min(...rawLons) > 180;
    const normLon = (lon) => crossesDateLine && lon < 0 ? lon + 360 : lon;
    const lats = rawPts.map((p) => p.lat);
    const lons = rawPts.map((p) => normLon(p.lon));
    const latSpan = Math.max(Math.max(...lats) - Math.min(...lats), 2);
    const lonSpan = Math.max(Math.max(...lons) - Math.min(...lons), 3);
    const minLat = Math.min(...lats) - latSpan * 0.16;
    const maxLat = Math.max(...lats) + latSpan * 0.16;
    const minLon = Math.min(...lons) - lonSpan * 0.12;
    const maxLon = Math.max(...lons) + lonSpan * 0.12;
    const W = 310;
    const H = 114;
    const P = 18;
    const pr = (lat, lon) => ({
      x: P + (normLon(lon) - minLon) / Math.max(maxLon - minLon, 0.1) * (W - P * 2),
      y: H - P - (lat - minLat) / Math.max(maxLat - minLat, 0.1) * (H - P * 2)
    });
    const pDep = pr(dep.lat, dep.lon);
    const pDest = pr(dest.lat, dest.lon);
    const pAltn = pr(altn.lat, altn.lon);
    const pAltn2 = altn2 ? pr(altn2.lat, altn2.lon) : null;
    const fixLine = fixes.map((f) => {
      const q = pr(f.lat, f.lon);
      return `${q.x.toFixed(1)},${q.y.toFixed(1)}`;
    }).join(" ");
    const enrDots = fixes.filter((f) => f.phase !== "DEP" && f.phase !== "DEST").map((f) => {
      const q = pr(f.lat, f.lon);
      return `<circle cx="${q.x.toFixed(1)}" cy="${q.y.toFixed(1)}" r="2" fill="#93c5fd" />`;
    }).join("");
    const altn2Svg = pAltn2 && altn2 ? `
      <line x1="${pDest.x.toFixed(1)}" y1="${pDest.y.toFixed(1)}" x2="${pAltn2.x.toFixed(1)}" y2="${pAltn2.y.toFixed(1)}" stroke="#f59e0b" stroke-width="1.3" stroke-dasharray="3 3" opacity="0.85" />
      <circle cx="${pAltn2.x.toFixed(1)}" cy="${pAltn2.y.toFixed(1)}" r="2.8" fill="#f59e0b" stroke="#090c11" stroke-width="1.1" />
      <text x="${pAltn2.x.toFixed(1)}" y="${(pAltn2.y - 7).toFixed(1)}" fill="#f59e0b" font-size="8" font-weight="600" font-family="JetBrains Mono" text-anchor="middle">${esc(altn2.icao)}</text>
    ` : "";
    let etpSvg = "";
    if (etp && typeof etp.etp_lat === "number" && typeof etp.etp_lon === "number") {
      const pe = pr(etp.etp_lat, etp.etp_lon);
      etpSvg = `
      <polygon points="${pe.x.toFixed(1)},${(pe.y - 4.5).toFixed(1)} ${(pe.x + 4.5).toFixed(1)},${pe.y.toFixed(1)} ${pe.x.toFixed(1)},${(pe.y + 4.5).toFixed(1)} ${(pe.x - 4.5).toFixed(1)},${pe.y.toFixed(1)}" fill="#f59e0b" stroke="#090c11" stroke-width="1" />
      <text x="${pe.x.toFixed(1)}" y="${(pe.y - 7).toFixed(1)}" fill="#f59e0b" font-size="7.5" font-weight="700" font-family="JetBrains Mono" text-anchor="middle">ETP ${etp.etp_divert_min ?? 0}m</text>
    `;
    }
    const sigCnt = hazards?.sigmet_hits?.length ?? 0;
    const resCnt = hazards?.restricted_hits?.length ?? 0;
    const hazardBadge = sigCnt > 0 || resCnt > 0 ? `<rect x="${W - 86}" y="5" width="80" height="14" rx="3" fill="rgba(239,68,68,0.22)" stroke="#ef4444" stroke-width="0.8" />
       <text x="${W - 46}" y="14.5" fill="#fca5a5" font-size="7.5" font-weight="700" font-family="JetBrains Mono" text-anchor="middle">${sigCnt > 0 ? `SIGMET \xD7${sigCnt}` : `R-ZONE \xD7${resCnt}`}</text>` : "";
    return `
    <svg class="inst-svg" height="114" viewBox="0 0 ${W} ${H}">
      <rect width="${W}" height="${H}" rx="4" fill="#090c11" />
      <polyline points="${fixLine}" fill="none" stroke="#38bdf8" stroke-width="2" />
      <line x1="${pDest.x.toFixed(1)}" y1="${pDest.y.toFixed(1)}" x2="${pAltn.x.toFixed(1)}" y2="${pAltn.y.toFixed(1)}" stroke="#fb923c" stroke-width="1.5" stroke-dasharray="4 3" />
      ${altn2Svg}
      ${enrDots}
      ${etpSvg}
      ${hazardBadge}
      <circle cx="${pDep.x.toFixed(1)}" cy="${pDep.y.toFixed(1)}" r="4" fill="#10b981" stroke="#090c11" stroke-width="1.5" />
      <text x="${pDep.x.toFixed(1)}" y="${(pDep.y - 7).toFixed(1)}" fill="#edf2f7" font-size="9.5" font-weight="700" font-family="JetBrains Mono" text-anchor="middle">${esc(dep.icao)}</text>
      <circle cx="${pDest.x.toFixed(1)}" cy="${pDest.y.toFixed(1)}" r="4" fill="#38bdf8" stroke="#090c11" stroke-width="1.5" />
      <text x="${pDest.x.toFixed(1)}" y="${(pDest.y - 7).toFixed(1)}" fill="#edf2f7" font-size="9.5" font-weight="700" font-family="JetBrains Mono" text-anchor="middle">${esc(dest.icao)}</text>
      <circle cx="${pAltn.x.toFixed(1)}" cy="${pAltn.y.toFixed(1)}" r="3.2" fill="#fb923c" stroke="#090c11" stroke-width="1.2" />
      <text x="${pAltn.x.toFixed(1)}" y="${(pAltn.y + 12).toFixed(1)}" fill="#fb923c" font-size="8.5" font-weight="600" font-family="JetBrains Mono" text-anchor="middle">${esc(altn.icao)}</text>
    </svg>
  `;
  }
  function buildCgSvg(ui) {
    const poly = ui.envelope || [];
    const pts = ui.points || [];
    const limits = ui.limits || { mtow: 79e3, mlw: 66e3 };
    const macs = [...poly.map((p) => p.mac), ...pts.map((p) => p.mac)];
    const wts = [...poly.map((p) => p.weight_kg), ...pts.map((p) => p.weight_kg)];
    const minM = Math.floor(Math.min(...macs) - 3);
    const maxM = Math.ceil(Math.max(...macs) + 3);
    const minW = Math.floor((Math.min(...wts) - 2e3) / 1e3) * 1e3;
    const maxW = Math.ceil((Math.max(...wts) + 2500) / 1e3) * 1e3;
    const W = 310;
    const H = 132;
    const PL = 34;
    const PR = 12;
    const PT = 12;
    const PB = 18;
    const mx = (m) => PL + (m - minM) / Math.max(maxM - minM, 1) * (W - PL - PR);
    const my = (w) => H - PB - (w - minW) / Math.max(maxW - minW, 1) * (H - PT - PB);
    const polyStr = poly.map((p) => `${mx(p.mac).toFixed(1)},${my(p.weight_kg).toFixed(1)}`).join(" ");
    const trajStr = pts.map((p) => `${mx(p.mac).toFixed(1)},${my(p.weight_kg).toFixed(1)}`).join(" ");
    const mtowY = my(limits.mtow).toFixed(1);
    const mlwY = my(limits.mlw).toFixed(1);
    const dots = pts.map((p, i) => {
      const cx = mx(p.mac);
      const cy = my(p.weight_kg);
      const fill = p.ok ? p.color : "#ef4444";
      let tx = cx;
      let ty = cy + 12;
      let anc = "middle";
      if (p.label === "TOW") {
        ty = cy - 7;
      } else if (p.label === "MID") {
        tx = cx - 7;
        ty = cy + 3;
        anc = "end";
      } else if (p.label === "LW") {
        tx = cx + 7;
        ty = cy + 3;
        anc = "start";
      } else if (i === 1) {
        ty = cy - 7;
      }
      return `
        <circle cx="${cx.toFixed(1)}" cy="${cy.toFixed(1)}" r="${p.label === "MID" ? 3.2 : 4.2}" fill="${fill}" stroke="#090c11" stroke-width="1.3" />
        <text x="${tx.toFixed(1)}" y="${ty.toFixed(1)}" fill="${fill}" font-size="${p.label === "MID" ? 8 : 8.8}" font-weight="700" font-family="JetBrains Mono" text-anchor="${anc}">${esc(p.label)} ${p.mac}%</text>
      `;
    }).join("");
    return `
    <svg class="inst-svg" height="132" viewBox="0 0 ${W} ${H}">
      <rect width="${W}" height="${H}" rx="4" fill="#090c11" />
      <line x1="${PL}" y1="${mtowY}" x2="${W - PR}" y2="${mtowY}" stroke="rgba(245,158,11,0.35)" stroke-dasharray="3 3" />
      <text x="${PL - 4}" y="${Number(mtowY) + 3}" fill="#f59e0b" font-size="8" font-family="JetBrains Mono" text-anchor="end">${(limits.mtow / 1e3).toFixed(0)}t</text>
      <line x1="${PL}" y1="${mlwY}" x2="${W - PR}" y2="${mlwY}" stroke="rgba(16,185,129,0.35)" stroke-dasharray="3 3" />
      <text x="${PL - 4}" y="${Number(mlwY) + 3}" fill="#10b981" font-size="8" font-family="JetBrains Mono" text-anchor="end">${(limits.mlw / 1e3).toFixed(0)}t</text>
      <polygon points="${polyStr}" fill="rgba(16,185,129,0.1)" stroke="#10b981" stroke-width="1.5" />
      <polyline points="${trajStr}" fill="none" stroke="rgba(237,242,247,0.45)" stroke-width="1.2" stroke-dasharray="2 2" />
      ${dots}
      <text x="${W / 2}" y="${H - 4}" fill="#5f7086" font-size="8" font-family="JetBrains Mono" text-anchor="middle">${esc(ui.aircraft_code)} \xB7 CG ENVELOPE (%MAC)</text>
    </svg>
  `;
  }
  function buildVerticalProfileSvg(ofp) {
    const nav = ofp.navlog || [];
    if (nav.length < 2) {
      return `<div class="insp-card" style="color:var(--ink-3)">\u822A\u6BB5\u6570\u636E\u4E0D\u8DB3\uFF0C\u65E0\u6CD5\u7ED8\u5236\u7EB5\u5256\u9762\u56FE\u3002</div>`;
    }
    const totalDist = Math.max(
      Number(ofp.route_dist_nm || 0),
      Number(nav[nav.length - 1].cum_nm || 0),
      1
    );
    const maxFl = Math.max(
      430,
      ...nav.map((n) => Number(n.fl || 0) + 40),
      Number(ofp.step_climb?.step_fl || 0) + 40
    );
    const W = 900;
    const H = 228;
    const PL = 52;
    const PR = 26;
    const PT = 30;
    const PB = 34;
    const sx = (nm) => PL + Math.min(Math.max(nm, 0), totalDist) / totalDist * (W - PL - PR);
    const sy = (fl) => H - PB - Math.min(Math.max(fl, 0), maxFl) / maxFl * (H - PT - PB);
    const flTicks = [0, 100, 200, 300, 350, 400].filter((f) => f <= maxFl);
    const gridLines = flTicks.map((fl) => {
      const y = sy(fl).toFixed(1);
      return `
        <line x1="${PL}" y1="${y}" x2="${W - PR}" y2="${y}" stroke="rgba(44,56,76,0.55)" stroke-width="1" stroke-dasharray="${fl === 0 ? "" : "2 4"}" />
        <text x="${PL - 6}" y="${(Number(y) + 3).toFixed(1)}" fill="#5f7086" font-size="9.5" font-family="JetBrains Mono" text-anchor="end">FL${String(fl).padStart(3, "0")}</text>
      `;
    }).join("");
    const moraPts = [];
    nav.forEach((lg, idx) => {
      const nm = lg.cum_nm ?? (idx === 0 ? 0 : totalDist - lg.rem_nm);
      const moraFl = Number(lg.mora_ft ?? 8e3) / 100;
      moraPts.push(`${sx(nm).toFixed(1)},${sy(moraFl).toFixed(1)}`);
    });
    const baseLineY = sy(0).toFixed(1);
    const moraPoly = `${sx(0).toFixed(1)},${baseLineY} ${moraPts.join(" ")} ${sx(totalDist).toFixed(1)},${baseLineY}`;
    const oeiCeilFl = ofp.etp ? Math.round(ofp.etp.oei_driftdown_ceiling_ft / 100) : 220;
    const oeiY = sy(oeiCeilFl);
    const oeiOk = ofp.etp ? ofp.etp.driftdown_terrain_ok : true;
    const oeiColor = oeiOk ? "#f59e0b" : "#ef4444";
    const profilePts = nav.map((lg, idx) => {
      const nm = lg.cum_nm ?? (idx === 0 ? 0 : totalDist - lg.rem_nm);
      return { x: sx(nm), y: sy(lg.fl), lg, nm };
    });
    const profileLine = profilePts.map((p) => `${p.x.toFixed(1)},${p.y.toFixed(1)}`).join(" ");
    const profileArea = `${profilePts[0].x.toFixed(1)},${baseLineY} ${profileLine} ${profilePts[profilePts.length - 1].x.toFixed(1)},${baseLineY}`;
    let etpMarker = "";
    if (ofp.etp && ofp.etp.etp_dist_from_dep_nm > 0) {
      const ex = sx(ofp.etp.etp_dist_from_dep_nm);
      const pillW = 148;
      const pillX = Math.min(Math.max(ex - pillW / 2, PL + 4), W - PR - pillW - 4);
      etpMarker = `
      <line x1="${ex.toFixed(1)}" y1="22" x2="${ex.toFixed(1)}" y2="${H - PB}" stroke="#fb923c" stroke-width="1.3" stroke-dasharray="4 3" />
      <rect x="${pillX.toFixed(1)}" y="5" width="${pillW}" height="16" rx="3" fill="rgba(251,146,60,0.18)" stroke="#fb923c" stroke-width="0.9" />
      <text x="${(pillX + pillW / 2).toFixed(1)}" y="16" fill="#fdba74" font-size="8.5" font-weight="700" font-family="JetBrains Mono" text-anchor="middle">ETP ${ofp.etp.etp_divert_min}m \xB7 ${esc(ofp.etp.etp_pair)}</text>
    `;
    }
    let stepBadge = "";
    if (ofp.step_climb?.step_climb_recommended && ofp.step_climb.step_at_frac) {
      const stepNm = totalDist * ofp.step_climb.step_at_frac;
      const stX = sx(stepNm);
      const stY = sy(ofp.step_climb.step_fl);
      stepBadge = `
      <circle cx="${stX.toFixed(1)}" cy="${stY.toFixed(1)}" r="4.5" fill="#10b981" stroke="#090c11" stroke-width="1.5" />
      <rect x="${(stX - 66).toFixed(1)}" y="${(stY + 7).toFixed(1)}" width="132" height="15" rx="3" fill="rgba(9,12,17,0.88)" stroke="rgba(16,185,129,0.5)" stroke-width="0.8" />
      <text x="${stX.toFixed(1)}" y="${(stY + 17.5).toFixed(1)}" fill="#34d399" font-size="8.5" font-weight="700" font-family="JetBrains Mono" text-anchor="middle">STEP FL${ofp.step_climb.step_fl} (-${ofp.step_climb.est_fuel_saved_kg}kg)</text>
    `;
    }
    const labelStep = profilePts.length > 10 ? 2 : 1;
    const fixMarks = profilePts.map((p, idx) => {
      const showLbl = idx === 0 || idx === profilePts.length - 1 || idx % labelStep === 0;
      const dotColor = idx === 0 ? "#10b981" : idx === profilePts.length - 1 ? "#38bdf8" : "#93c5fd";
      return `
        <circle cx="${p.x.toFixed(1)}" cy="${p.y.toFixed(1)}" r="${idx === 0 || idx === profilePts.length - 1 ? 3.8 : 2.6}" fill="${dotColor}" stroke="#090c11" stroke-width="1.2" />
        ${showLbl ? `<text x="${p.x.toFixed(1)}" y="${H - PB + 13}" fill="#9aa8bc" font-size="8.5" font-family="JetBrains Mono" text-anchor="middle">${esc(p.lg.fix)}</text>
               <text x="${p.x.toFixed(1)}" y="${H - PB + 24}" fill="#5f7086" font-size="7.5" font-family="JetBrains Mono" text-anchor="middle">${Math.round(p.nm)}nm</text>` : ""}
      `;
    }).join("");
    const oeiLblText = `OEI DRIFT-DOWN CEILING FL${oeiCeilFl} (${oeiOk ? "CLEAR" : "TERRAIN CONFLICT"})`;
    return `
    <div class="vprof-card">
      <div class="vprof-head">
        <div class="insp-card-head" style="margin-bottom:0">Vertical Flight Profile \xB7 Step-Climb \xB7 OEI Drift-Down &amp; MORA Terrain Clearance</div>
        <div class="vprof-legend">
          <span><i class="swatch" style="background:#38bdf8"></i>Cruise/Step Profile</span>
          <span><i class="swatch" style="background:${oeiColor}"></i>OEI Drift-Down FL${oeiCeilFl}</span>
          <span><i class="swatch" style="background:rgba(245,158,11,0.55)"></i>MORA Terrain Floor</span>
          <span><i class="swatch" style="background:#fb923c"></i>ETP Marker</span>
        </div>
      </div>
      <svg class="vprof-svg" viewBox="0 0 ${W} ${H}" role="img" aria-label="Vertical Flight Profile Chart">
        <rect width="${W}" height="${H}" rx="4" fill="#090c11" />
        ${gridLines}
        <polygon points="${moraPoly}" fill="rgba(245,158,11,0.14)" />
        <polyline points="${moraPts.join(" ")}" fill="none" stroke="rgba(245,158,11,0.7)" stroke-width="1.4" />
        <polygon points="${profileArea}" fill="rgba(56,189,248,0.09)" />
        <line x1="${PL}" y1="${oeiY.toFixed(1)}" x2="${W - PR}" y2="${oeiY.toFixed(1)}" stroke="${oeiColor}" stroke-width="1.3" stroke-dasharray="6 4" opacity="0.85" />
        <rect x="${PL + 8}" y="${(oeiY - 15).toFixed(1)}" width="232" height="13" rx="2.5" fill="rgba(9,12,17,0.86)" />
        <text x="${PL + 13}" y="${(oeiY - 5.5).toFixed(1)}" fill="${oeiColor}" font-size="8.5" font-weight="700" font-family="JetBrains Mono" text-anchor="start">${oeiLblText}</text>
        ${etpMarker}
        <polyline points="${profileLine}" fill="none" stroke="#38bdf8" stroke-width="2.4" stroke-linejoin="round" />
        ${stepBadge}
        ${fixMarks}
      </svg>
    </div>
  `;
  }

  // src/canvas.ts
  var _callbacks = {
    onRenderInspector: () => {
    },
    onScheduleAutoRun: () => {
    },
    onOpenOfp: () => {
    }
  };
  function initCanvasCallbacks(cb) {
    _callbacks = cb;
  }
  function screenToStage(cx, cy) {
    const r = getDom().viewport.getBoundingClientRect();
    return {
      x: (cx - r.left - state.view.x) / state.view.zoom,
      y: (cy - r.top - state.view.y) / state.view.zoom
    };
  }
  function applyTransform() {
    const dom = getDom();
    dom.stage.style.transform = `translate(${state.view.x}px, ${state.view.y}px) scale(${state.view.zoom})`;
    dom.zoomReadout.textContent = `${Math.round(state.view.zoom * 100)}%`;
  }
  function bezier(x1, y1, x2, y2) {
    const dx = Math.max(Math.abs(x2 - x1) * 0.46, 52);
    return `M ${x1} ${y1} C ${x1 + dx} ${y1}, ${x2 - dx} ${y2}, ${x2} ${y2}`;
  }
  function addNode(nodeType, customPos = null) {
    const s = state.schemas[nodeType];
    if (!s) return;
    let pos = customPos;
    if (!pos) {
      const r = getDom().viewport.getBoundingClientRect();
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
      _callbacks.onRenderInspector();
    });
  }
  function duplicateNode(nodeId) {
    const orig = state.workflow.nodes.find((n) => n.id === nodeId);
    if (!orig) return;
    const clone = {
      id: uid("n"),
      type: orig.type,
      position: { x: Math.round(orig.position.x + 36), y: Math.round(orig.position.y + 36) },
      params: JSON.parse(JSON.stringify(orig.params || {}))
    };
    state.workflow.nodes.push(clone);
    state.selectedNodeId = clone.id;
    renderNodes();
    requestAnimationFrame(() => {
      renderEdges();
      _callbacks.onRenderInspector();
    });
    toast(`\u5DF2\u590D\u5236\u8282\u70B9 ${state.schemas[orig.type]?.title || orig.type}`, "info", 1800);
  }
  function disconnectNodeEdges(nodeId) {
    const before = state.workflow.edges.length;
    state.workflow.edges = state.workflow.edges.filter((e) => e.source !== nodeId && e.target !== nodeId);
    if (state.workflow.edges.length !== before) {
      renderEdges();
      toast("\u5DF2\u65AD\u5F00\u8BE5\u8282\u70B9\u5168\u90E8\u8FDE\u7EBF", "info", 1600);
    }
  }
  function removeNode(nodeId) {
    state.workflow.nodes = state.workflow.nodes.filter((n) => n.id !== nodeId);
    state.workflow.edges = state.workflow.edges.filter((e) => e.source !== nodeId && e.target !== nodeId);
    delete state.results[nodeId];
    if (state.selectedNodeId === nodeId) state.selectedNodeId = null;
    renderNodes();
    requestAnimationFrame(() => {
      renderEdges();
      _callbacks.onRenderInspector();
    });
  }
  function setNodeLiveStatus(nodeId, liveState, label) {
    const card = getDom().nodesLayer.querySelector(`.node-card[data-node-id="${CSS.escape(nodeId)}"]`);
    if (!card) return;
    card.classList.toggle("is-running", liveState === "running");
    const chip = card.querySelector(".exec-chip");
    if (!chip) return;
    chip.className = `exec-chip ${liveState}`;
    if (liveState === "running") {
      chip.textContent = label || "RUN...";
    } else if (liveState === "cached") {
      chip.textContent = "CACHE";
    } else if (liveState === "error") {
      chip.textContent = "ERR";
    } else {
      chip.textContent = label || "OK";
    }
  }
  function syncSelectionHighlight() {
    getDom().nodesLayer.querySelectorAll(".node-card").forEach((el) => {
      el.classList.toggle("is-selected", el.dataset.nodeId === state.selectedNodeId);
    });
  }
  function renderNodes() {
    const layer = getDom().nodesLayer;
    layer.innerHTML = "";
    for (const node of state.workflow.nodes) {
      const el = buildNodeElement(node);
      if (el) layer.appendChild(el);
    }
  }
  function buildNodeElement(node) {
    const schema = state.schemas[node.type];
    if (!schema) return null;
    const res = state.results[node.id];
    const card = document.createElement("div");
    card.className = "node-card";
    card.dataset.nodeId = node.id;
    if (schema.widget && [
      "route_map",
      "fuel_bar",
      "cg_envelope",
      "compliance_matrix",
      "scenario_diff",
      "rwy_perf_panel",
      "flight_watch_panel",
      "divert_panel"
    ].includes(schema.widget)) {
      card.classList.add("is-instrument");
    }
    if (state.selectedNodeId === node.id) card.classList.add("is-selected");
    const provStatus = res?.provenance?.status || "";
    const badData = ["INVALID", "EXPIRED", "UNAVAILABLE"].includes(provStatus);
    if (res?.ui?.decision === "NO-GO" || badData) card.classList.add("is-nogo");
    card.style.left = `${node.position.x}px`;
    card.style.top = `${node.position.y}px`;
    card.addEventListener("mousedown", () => {
      if (state.selectedNodeId !== node.id) {
        state.selectedNodeId = node.id;
        syncSelectionHighlight();
        _callbacks.onRenderInspector();
      }
    });
    card.addEventListener("contextmenu", (e) => {
      e.preventDefault();
      e.stopPropagation();
      state.selectedNodeId = node.id;
      syncSelectionHighlight();
      _callbacks.onRenderInspector();
      showContextMenu(e.clientX, e.clientY, [
        { label: `\u590D\u5236\u8282\u70B9 \xB7 ${schema.title}`, shortcut: "Dup", onSelect: () => duplicateNode(node.id) },
        { label: "\u65AD\u5F00\u8BE5\u8282\u70B9\u5168\u90E8\u8FDE\u7EBF", onSelect: () => disconnectNodeEdges(node.id) },
        { label: "\u5220\u9664\u8282\u70B9", shortcut: "Del", danger: true, dividerBefore: true, onSelect: () => removeNode(node.id) }
      ]);
    });
    const head = document.createElement("div");
    head.className = "node-head";
    const execHtml = !res ? `<span class="exec-chip idle">IDLE</span>` : res.cache_hit ? `<span class="exec-chip cached" title="Unchanged subgraph resolved from provenance-aware hash cache">CACHE</span>` : `<span class="exec-chip executed">${res.duration_ms}ms</span>`;
    head.innerHTML = `
    <div class="node-head-left">
      ${schema.is_modifier ? `<span class="tag-mod">MOD</span>` : ""}
      <span class="node-title">${esc(schema.title)}</span>
    </div>
    <div class="node-head-right">
      ${execHtml}
      <button type="button" class="node-close" title="\u5220\u9664\u8282\u70B9">\xD7</button>
    </div>
  `;
    head.querySelector(".node-close")?.addEventListener("click", (e) => {
      e.stopPropagation();
      removeNode(node.id);
    });
    head.addEventListener("mousedown", (e) => {
      if (e.target.closest(".node-close")) return;
      e.stopPropagation();
      state.selectedNodeId = node.id;
      syncSelectionHighlight();
      _callbacks.onRenderInspector();
      const pt = screenToStage(e.clientX, e.clientY);
      state.draggingNode = {
        nodeId: node.id,
        el: card,
        ox: pt.x - node.position.x,
        oy: pt.y - node.position.y
      };
    });
    card.appendChild(head);
    if (schema.inputs.length || schema.outputs.length) {
      const ports = document.createElement("div");
      ports.className = "node-ports";
      const inCol = document.createElement("div");
      inCol.className = "port-col in";
      for (const p of schema.inputs) {
        const meta = state.socketTypes[p.type] || { color: "#64748b", label_zh: p.type };
        const dotColor = safeCssColor(meta.color, "#64748b");
        const row = document.createElement("div");
        row.className = "port-row in";
        row.innerHTML = `
        <span class="port-dot" data-nid="${esc(node.id)}" data-port="${esc(p.name)}" data-type="${esc(p.type)}" data-dir="in" style="background:${dotColor}" title="${esc(p.label)} (${esc(p.type)})"></span>
        <span class="port-name">${esc(p.label)}${p.optional ? "?" : ""}</span>
      `;
        const dot = row.querySelector(".port-dot");
        dot?.addEventListener("mouseup", (ev) => finishWire(ev, node.id, p.name, p.type));
        dot?.addEventListener("dblclick", (ev) => {
          ev.stopPropagation();
          disconnectInput(node.id, p.name);
        });
        inCol.appendChild(row);
      }
      const outCol = document.createElement("div");
      outCol.className = "port-col out";
      for (const p of schema.outputs) {
        const meta = state.socketTypes[p.type] || { color: "#64748b", label_zh: p.type };
        const dotColor = safeCssColor(meta.color, "#64748b");
        const row = document.createElement("div");
        row.className = "port-row out";
        row.innerHTML = `
        <span class="port-dot" data-nid="${esc(node.id)}" data-port="${esc(p.name)}" data-type="${esc(p.type)}" data-dir="out" style="background:${dotColor}" title="Drag to connect \xB7 ${esc(p.type)}"></span>
        <span class="port-name">${esc(p.label)}</span>
      `;
        row.querySelector(".port-dot")?.addEventListener(
          "mousedown",
          (ev) => startWire(ev, node.id, p.name, p.type, dotColor)
        );
        outCol.appendChild(row);
      }
      ports.appendChild(inCol);
      ports.appendChild(outCol);
      card.appendChild(ports);
    }
    if (schema.is_modifier) {
      const bar = document.createElement("div");
      bar.className = "mod-quick-bar";
      const enabled = Boolean(node.params?.enabled ?? true);
      const melId = String(node.params?.mel_id || "NONE");
      bar.innerHTML = `
      <span class="mod-quick-label">${esc(melId)}</span>
      <label class="switch" title="\u542F\u7528/\u65C1\u8DEF\u6B64\u6784\u578B\u4FEE\u6B63">
        <input type="checkbox" ${enabled ? "checked" : ""} />
        <span class="switch-track"></span>
      </label>
    `;
      const chk = bar.querySelector("input");
      chk?.addEventListener("mousedown", (e) => e.stopPropagation());
      chk?.addEventListener("change", () => {
        if (!node.params) node.params = {};
        node.params.enabled = chk.checked;
        if (state.selectedNodeId === node.id) _callbacks.onRenderInspector();
        _callbacks.onScheduleAutoRun();
      });
      card.appendChild(bar);
    }
    if (res?.kpi && res.kpi.length > 0) {
      const kpi = document.createElement("div");
      kpi.className = "kpi-grid";
      kpi.innerHTML = res.kpi.map((item) => `<div class="kpi-cell"><div class="kpi-k">${esc(item.k)}</div><div class="kpi-v">${esc(item.v)}</div></div>`).join("");
      card.appendChild(kpi);
    }
    if (res?.ui && schema.widget) {
      const inst = document.createElement("div");
      inst.className = "node-instrument";
      inst.appendChild(renderInstrument(schema.widget, res.ui, node.id, { onOpenOfp: _callbacks.onOpenOfp }));
      card.appendChild(inst);
    }
    const foot = document.createElement("div");
    foot.className = "node-foot";
    foot.textContent = res ? res.summary : schema.subtitle;
    foot.title = foot.textContent;
    card.appendChild(foot);
    return card;
  }
  function portCoords(nid, port, dir) {
    const dom = getDom();
    const sel = `.port-dot[data-nid="${CSS.escape(nid)}"][data-port="${CSS.escape(port)}"][data-dir="${dir}"]`;
    const dot = dom.nodesLayer.querySelector(sel);
    if (!dot) return null;
    const dr = dot.getBoundingClientRect();
    const sr = dom.stage.getBoundingClientRect();
    return {
      x: (dr.left + dr.width / 2 - sr.left) / state.view.zoom,
      y: (dr.top + dr.height / 2 - sr.top) / state.view.zoom
    };
  }
  function renderEdges() {
    const dom = getDom();
    dom.edgesGroup.innerHTML = "";
    for (const e of state.workflow.edges) {
      const p1 = portCoords(e.source, e.source_port, "out");
      const p2 = portCoords(e.target, e.target_port, "in");
      if (!p1 || !p2) continue;
      const sn = state.workflow.nodes.find((n) => n.id === e.source);
      const ss = sn ? state.schemas[sn.type] : null;
      const pm = ss?.outputs?.find((p) => p.name === e.source_port);
      const color = (pm ? state.socketTypes[pm.type]?.color : null) || "#64748b";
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
    const dom = getDom();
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
      target_port: targetPort
    });
    renderEdges();
    _callbacks.onScheduleAutoRun();
  }
  function disconnectInput(targetId, targetPort) {
    state.workflow.edges = state.workflow.edges.filter(
      (e) => !(e.target === targetId && e.target_port === targetPort)
    );
    renderEdges();
  }
  function clearWire() {
    state.connecting = null;
    const dom = getDom();
    dom.tempWire.setAttribute("d", "");
    dom.nodesLayer.querySelectorAll(".port-dot").forEach((d) => d.classList.remove("compatible", "incompatible"));
  }
  function fitView() {
    const dom = getDom();
    const cards = Array.from(dom.nodesLayer.querySelectorAll(".node-card"));
    if (!cards.length) return;
    let minX = Infinity;
    let minY = Infinity;
    let maxX = -Infinity;
    let maxY = -Infinity;
    for (const c of cards) {
      const n = state.workflow.nodes.find((x) => x.id === c.dataset.nodeId);
      if (!n) continue;
      minX = Math.min(minX, n.position.x);
      minY = Math.min(minY, n.position.y);
      maxX = Math.max(maxX, n.position.x + (c.offsetWidth || 268));
      maxY = Math.max(maxY, n.position.y + (c.offsetHeight || 200));
    }
    const r = dom.viewport.getBoundingClientRect();
    const padX = 34;
    const padTop = 52;
    const padBot = 58;
    const availW = Math.max(r.width - padX * 2, 160);
    const availH = Math.max(r.height - padTop - padBot, 160);
    const zoom = Math.min(
      0.95,
      Math.max(0.18, Math.min(availW / Math.max(maxX - minX, 1), availH / Math.max(maxY - minY, 1)))
    );
    state.view.zoom = zoom;
    state.view.x = Math.round(padX + (availW - (maxX - minX) * zoom) / 2 - minX * zoom);
    state.view.y = Math.round(padTop + (availH - (maxY - minY) * zoom) / 2 - minY * zoom);
    applyTransform();
    renderEdges();
  }
  function zoomCenter(factor) {
    const r = getDom().viewport.getBoundingClientRect();
    const cx = r.width / 2;
    const cy = r.height / 2;
    const nz = Math.min(1.6, Math.max(0.18, state.view.zoom * factor));
    const ratio = nz / state.view.zoom;
    state.view.x = cx - (cx - state.view.x) * ratio;
    state.view.y = cy - (cy - state.view.y) * ratio;
    state.view.zoom = nz;
    applyTransform();
  }
  async function runAutoLayout() {
    try {
      const positions = await autoLayoutApi(state.workflow.nodes, state.workflow.edges);
      for (const n of state.workflow.nodes) {
        if (positions[n.id]) n.position = positions[n.id];
      }
      renderNodes();
      requestAnimationFrame(() => requestAnimationFrame(fitView));
      toast("\u62D3\u6251\u5C42\u7EA7\u81EA\u52A8\u6392\u7248\u5B8C\u6210", "success", 2e3);
    } catch (err) {
      toast(err instanceof Error ? err.message : String(err), "error");
    }
  }

  // src/inspector.ts
  function renderInspector(onScheduleAutoRun) {
    const dom = getDom();
    const node = state.workflow.nodes.find((n) => n.id === state.selectedNodeId);
    const schema = node ? state.schemas[node.type] : null;
    if (!node || !schema) {
      dom.inspTitle.textContent = "\u672A\u9009\u4E2D\u8282\u70B9";
      dom.inspSub.textContent = "\u70B9\u51FB\u753B\u5E03\u8282\u70B9\u67E5\u770B\u53C2\u6570\u4E0E\u9065\u6D4B";
      dom.inspectorContent.innerHTML = `<div class="insp-card" style="color:var(--ink-3)">\u5728\u753B\u5E03\u4E2D\u70B9\u51FB\u4EFB\u610F\u8282\u70B9\u4EE5\u914D\u7F6E\u53C2\u6570\u3001\u67E5\u770B\u7ED3\u6784\u5316\u8F93\u51FA\u6216\u68C0\u89C6\u5DE5\u7A0B\u89C4\u8303\u3002</div>`;
      return;
    }
    const res = state.results[node.id];
    dom.inspTitle.textContent = schema.title;
    dom.inspSub.textContent = `${schema.subtitle} \xB7 ${schema.standard_ref}`;
    dom.inspectorContent.innerHTML = "";
    if (state.inspectorTab === "params") {
      if (!schema.params || schema.params.length === 0) {
        dom.inspectorContent.innerHTML = `<div class="insp-card" style="color:var(--ink-3)">\u8BE5\u8282\u70B9\u65E0\u53EF\u914D\u7F6E\u53C2\u6570\u3002</div>`;
        return;
      }
      for (const p of schema.params) {
        const val = node.params?.[p.name] ?? p.default;
        dom.inspectorContent.appendChild(buildInspectorControl(node, p, val, onScheduleAutoRun));
      }
      return;
    }
    if (state.inspectorTab === "telemetry") {
      if (!res) {
        dom.inspectorContent.innerHTML = `<div class="insp-card" style="color:var(--ink-3)">\u5C1A\u672A\u6267\u884C\u5DE5\u4F5C\u6D41\u3002</div>`;
        return;
      }
      const metaCard = document.createElement("div");
      metaCard.className = "insp-card";
      metaCard.innerHTML = `
      <div class="insp-card-head">Execution Profile</div>
      <div class="strip-row"><span>STATUS</span><span>${esc(res.status)}</span></div>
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
        <div class="insp-card-head">Data Provenance &amp; Version</div>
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
      if (res.node_type === "ReleaseGate" && Array.isArray(res.ui?.checks)) {
        const checks = res.ui.checks;
        const listCard = document.createElement("div");
        listCard.className = "insp-card";
        listCard.innerHTML = `<div class="insp-card-head">Compliance Audit Checks (${checks.length})</div>` + checks.map(
          (c) => `
          <div style="padding:5px 0;border-bottom:1px solid var(--line-1)">
            <div style="display:flex;justify-content:space-between;font-weight:600;font-size:11px;color:${c.status === "FAIL" ? "var(--fail)" : c.status === "WARN" ? "var(--warn)" : "var(--go)"}">
              <span>${esc(c.code)} \xB7 ${esc(c.title)}</span><span>${esc(c.status)}</span>
            </div>
            <div style="font-size:11px;color:var(--ink-2);margin-top:2px">${esc(c.detail)}</div>
          </div>
        `
        ).join("");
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
      <div class="code-path">${esc(schema.source_path || "-")}</div>
    </div>
  `;
  }
  function buildInspectorControl(node, p, val, onScheduleAutoRun) {
    const wrap = document.createElement("div");
    wrap.className = p.type === "boolean" ? "prop-group inline" : "prop-group";
    wrap.innerHTML = `<label class="prop-label"><span>${esc(p.label)}</span>${p.unit ? `<span class="prop-unit">${esc(p.unit)}</span>` : ""}</label>`;
    const setVal = (v) => {
      if (!node.params) node.params = {};
      node.params[p.name] = v;
      if (node.type === "MELDeviation") renderNodes();
      requestAnimationFrame(renderEdges);
      onScheduleAutoRun();
    };
    if (p.type === "boolean") {
      const sw = document.createElement("label");
      sw.className = "switch";
      const inp2 = document.createElement("input");
      inp2.type = "checkbox";
      inp2.checked = Boolean(val);
      inp2.addEventListener("change", () => setVal(inp2.checked));
      sw.appendChild(inp2);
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
      if (p.min !== void 0) inp.min = String(p.min);
      if (p.max !== void 0) inp.max = String(p.max);
      if (p.step !== void 0) inp.step = String(p.step);
    }
    inp.value = String(val ?? "");
    inp.addEventListener("input", () => {
      if (p.type === "number") {
        const parsed = parseFloat(inp.value);
        if (Number.isNaN(parsed)) return;
        setVal(parsed);
      } else {
        setVal(inp.value);
      }
    });
    wrap.appendChild(inp);
    return wrap;
  }

  // src/occ_desk.ts
  var _callbacks2 = null;
  var _batchSummary = {};
  var _lastBlastResult = null;
  var _lastBlastQuery = { airport_icao: "ZBAA", runway_ident: "", aircraft_reg: "" };
  function initOccDeskCallbacks(cbs) {
    _callbacks2 = cbs;
  }
  function buildOccDeskSummaryCounts(releases) {
    let go = 0;
    let caution = 0;
    let nogo = 0;
    let jointReleased = 0;
    for (const r of releases) {
      const d = String(r.decision || "").toUpperCase();
      if (d === "GO") go += 1;
      else if (d === "CAUTION") caution += 1;
      else nogo += 1;
      if (r.status === "JOINT_RELEASED") jointReleased += 1;
    }
    return { total: releases.length, go, caution, nogo, jointReleased };
  }
  function mapTimelineToGanttFlights(timelineFlights) {
    return timelineFlights.map((f) => {
      const startHr = Number.isFinite(f.std_utc_hr) ? f.std_utc_hr : 0;
      const durHr = Number.isFinite(f.duration_hr) && f.duration_hr > 0 ? f.duration_hr : 1.5;
      const tail = f.aircraft_reg ? ` \xB7 ${f.aircraft_reg}` : "";
      const statusBit = f.efb_status && f.efb_status !== "PENDING" ? f.efb_status : f.lifecycle_state;
      return {
        id: f.release_id,
        flightNo: `${f.flight_no} v${f.version}`,
        route: `${f.dep_icao}-${f.dest_icao}${tail}`,
        decision: f.decision,
        startHourUtc: startHr,
        durationHr: durHr,
        metaTag: `${f.decision} \xB7 ${statusBit}`
      };
    });
  }
  function renderOccFleetGanttSvg(flights) {
    const w = 820;
    const rowH = 26;
    const topPad = 24;
    const leftPad = 196;
    const rightPad = 16;
    const plotW = w - leftPad - rightPad;
    if (!flights.length) {
      return `<div style="background:#0a1320;border:1px solid var(--line-1);border-radius:6px;padding:16px 14px;font-size:12px;color:#94a3b8;text-align:center">\u6570\u636E\u5E93\u5C1A\u65E0\u5F52\u6863\u653E\u884C\u5355 \u2014 \u6267\u884C\u5DE5\u4F5C\u6D41\u5E76\u70B9\u51FB\u300C\u5F52\u6863\u653E\u884C\u5355\u300D\u540E\uFF0C\u6B64\u5904\u5C06\u6309\u771F\u5B9E STD/EET\u3001EFB \u4E0E AFTN CTOT \u5B9E\u65F6\u6E32\u67D3 24H UTC \u673A\u961F\u8FD0\u884C\u7518\u7279\u56FE\uFF08\u4E0D\u518D\u4F7F\u7528\u865A\u6784\u5360\u4F4D\u822A\u73ED\uFF09\u3002</div>`;
    }
    const h = Math.max(88, topPad + flights.length * rowH + 10);
    const ticks = [];
    for (let hr = 0; hr <= 24; hr += 3) {
      const x = leftPad + hr / 24 * plotW;
      ticks.push(
        `<line x1="${x.toFixed(1)}" y1="${topPad - 4}" x2="${x.toFixed(1)}" y2="${h - 6}" stroke="#233246" stroke-width="1"/><text x="${x.toFixed(1)}" y="14" text-anchor="middle" fill="#7c93ad" font-size="9.5" font-family="monospace">${String(hr).padStart(2, "0")}Z</text>`
      );
    }
    const rows = flights.map((fl, idx) => {
      const y = topPad + idx * rowH;
      const clampedStart = Math.max(0, Math.min(23.5, fl.startHourUtc));
      const x1 = leftPad + clampedStart / 24 * plotW;
      const bw = Math.max(46, Math.min(24 - clampedStart, Math.max(0.8, fl.durationHr)) / 24 * plotW);
      const dec = (fl.decision || "STANDBY").toUpperCase();
      const fill = dec === "GO" ? "#10b981" : dec === "CAUTION" ? "#f59e0b" : dec === "NO-GO" ? "#ef4444" : "#38bdf8";
      const statusSuffix = fl.metaTag && fl.metaTag.includes("\xB7") ? fl.metaTag.split("\xB7").slice(1).join("\xB7").trim() : "";
      const suffixEl = statusSuffix ? `<text x="${Math.min(w - rightPad - 4, x1 + bw + 6).toFixed(1)}" y="${y + 15.5}" fill="#94a3b8" font-size="8.8" font-family="monospace">${esc(statusSuffix.slice(0, 16))}</text>` : "";
      return `<text x="8" y="${y + 16}" fill="#dbe7f3" font-size="10" font-family="monospace">${esc(fl.flightNo)} ${esc(fl.route)}</text><rect x="${x1.toFixed(1)}" y="${y + 4}" width="${bw.toFixed(1)}" height="17" rx="4" fill="${fill}" fill-opacity="0.88"/><text x="${(x1 + 5).toFixed(1)}" y="${y + 15.5}" fill="#06111c" font-size="8.8" font-weight="700" font-family="monospace">${esc(dec)}</text>` + suffixEl;
    }).join("");
    return `<svg class="occ-gantt-svg" viewBox="0 0 ${w} ${h}" width="100%" style="background:#0a1320;border:1px solid var(--line-1);border-radius:6px;display:block">${ticks.join("")}${rows}</svg>`;
  }
  function renderBlastRadiusPanel() {
    const res = _lastBlastResult;
    const resultHtml = !res ? `<div style="font-size:11.5px;color:var(--ink-3);margin-top:8px">\u8F93\u5165\u53D7 NOTAM \u5F71\u54CD\u7684\u673A\u573A/\u8DD1\u9053\uFF08\u5982 <code>ZBAA</code> / <code>36R</code>\uFF09\u6216\u65B0\u5F00 MEL \u6545\u969C\u673A\u53F7\uFF08\u5982 <code>B-5421</code>\uFF09\uFF0C\u5B9E\u65F6\u68C0\u7D22\u6570\u636E\u5E93\u5185\u53D7\u5F71\u54CD\u7684\u6D3B\u8DC3\u653E\u884C\u5355\u3002</div>` : res.impacted_count === 0 ? `<div style="font-size:11.5px;color:#a7f3d0;margin-top:8px">\u2713 \u7206\u70B8\u534A\u5F84\u8BC4\u4F30\u5B8C\u6210\uFF08\u5171\u626B\u63CF ${res.total_active_flights} \u73ED\u6D3B\u8DC3\u5F52\u6863\uFF09\uFF1A<strong>0 \u73ED\u53D7\u5F71\u54CD</strong>\u3002</div>` : `
      <div style="margin-top:8px">
        <div style="font-size:11.5px;color:#fecaca;margin-bottom:6px"><strong>\u26A0 \u547D\u4E2D ${res.impacted_count} / ${res.total_active_flights} \u73ED\u6D3B\u8DC3\u5F52\u6863\u9700\u91CD\u7B97\u653E\u884C\uFF1A</strong></div>
        <div class="ofp-table-wrap">
          <table class="ofp-table">
            <thead><tr><th>\u822A\u73ED</th><th>\u822A\u6BB5</th><th>\u673A\u53F7</th><th>\u5F71\u54CD\u539F\u56E0</th><th>\u64CD\u4F5C</th></tr></thead>
            <tbody>
              ${res.impacted_flights.map(
      (f) => `
                  <tr>
                    <td><strong>${esc(f.flight_no)}</strong> <span class="mono-chip">v${f.version}</span></td>
                    <td>${esc(f.dep_icao)} \u2192 ${esc(f.dest_icao)}</td>
                    <td>${esc(f.aircraft_reg || "-")}</td>
                    <td style="font-size:11px;color:#fde68a">${esc((f.impact_reasons || []).join("; "))}</td>
                    <td><button type="button" class="btn btn-secondary btn-occ-signoff" data-rid="${esc(f.release_id)}" style="height:22px;padding:0 8px;font-size:11px">\u5904\u7F6E / \u53CC\u7B7E</button></td>
                  </tr>`
    ).join("")}
            </tbody>
          </table>
        </div>
      </div>
    `;
    return `
    <div class="ofp-section" style="margin-bottom:14px">
      <div class="ofp-section-head">
        <h4>\u673A\u961F\u7206\u70B8\u534A\u5F84\u5F71\u54CD\u8BC4\u4F30 (Fleet Blast Radius Analyzer \xB7 DB Live Query)</h4>
      </div>
      <div style="display:flex;gap:8px;flex-wrap:wrap;align-items:center">
        <input id="blast-apt" class="field-input" style="max-width:120px" placeholder="\u673A\u573A ICAO (ZBAA)" value="${esc(_lastBlastQuery.airport_icao)}" />
        <input id="blast-rwy" class="field-input" style="max-width:110px" placeholder="\u8DD1\u9053 (\u5982 36R)" value="${esc(_lastBlastQuery.runway_ident)}" />
        <input id="blast-reg" class="field-input" style="max-width:120px" placeholder="\u673A\u53F7 (\u5982 B-5421)" value="${esc(_lastBlastQuery.aircraft_reg)}" />
        <button type="button" id="btn-run-blast" class="btn btn-primary" style="height:28px;padding:0 12px;font-size:11.5px">\u8BC4\u4F30\u5F71\u54CD\u822A\u73ED</button>
      </div>
      <div id="blast-radius-result">${resultHtml}</div>
    </div>
  `;
  }
  async function openOccDeskModal() {
    const dom = getDom();
    dom.occDeskBackdrop.hidden = false;
    await refreshOccDeskModal();
  }
  async function refreshOccDeskModal() {
    const dom = getDom();
    dom.occDeskBody.innerHTML = `<div class="empty-state">\u52A0\u8F7D OCC \u591A\u822A\u73ED\u5E2D\u4F4D\u961F\u5217...</div>`;
    try {
      const [{ releases }, timelineResp] = await Promise.all([
        listReleasesApi(50),
        fetchFleetTimelineApi(80).catch(() => ({ ok: false, airline_id: "DEFAULT", flights: [] }))
      ]);
      const counts = buildOccDeskSummaryCounts(releases);
      const timelineFlights = timelineResp.flights || [];
      const ganttFlights = mapTimelineToGanttFlights(timelineFlights);
      const alertFlights = ganttFlights.filter((f) => f.decision === "NO-GO" || f.decision === "CAUTION");
      const alertBanner = alertFlights.length > 0 ? `<div style="background:rgba(239,68,68,0.12);border:1px solid rgba(239,68,68,0.45);border-radius:6px;padding:8px 12px;margin-bottom:12px;font-size:12px;color:#fecaca"><strong>\u26A0 \u5F02\u5E38\u9A71\u52A8\u544A\u8B66\u961F\u5217 (${alertFlights.length})\uFF1A</strong> ${alertFlights.map((a) => `${esc(a.flightNo)} [${esc(a.decision)}]`).join(" \xB7 ")}</div>` : `<div style="background:rgba(16,185,129,0.10);border:1px solid rgba(16,185,129,0.35);border-radius:6px;padding:8px 12px;margin-bottom:12px;font-size:12px;color:#a7f3d0"><strong>\u2713 \u5F02\u5E38\u9A71\u52A8\u544A\u8B66\u961F\u5217\u6E05\u96F6\uFF1A</strong> \u5F53\u524D\u6570\u636E\u5E93\u6D3B\u8DC3\u5F52\u6863\u65E0\u5F85\u5904\u7406 NO-GO / CAUTION \u544A\u8B66\uFF08\u5171 ${timelineFlights.length} \u73ED\u771F\u5B9E\u5F52\u6863\uFF09\u3002</div>`;
      const timelineById = new Map(timelineFlights.map((tf) => [tf.release_id, tf]));
      const releaseRows = releases.length === 0 ? `<tr><td colspan="7" style="text-align:center;color:var(--ink-3);padding:16px">\u6682\u65E0\u5F52\u6863\u653E\u884C\u5355 \u2014 \u53EF\u5728\u4E0B\u65B9\u9884\u8BBE\u822A\u73ED\u5E2D\u4F4D\u6279\u91CF\u89E3\u7B97\u6216\u6253\u5F00\u4EFB\u610F\u822A\u73ED\u5F52\u6863\u3002</td></tr>` : releases.map((r) => {
        const lc = String(r.lifecycle_state || r.status || "PLANNED");
        const reg = String(r.aircraft_reg || "-");
        const tf = timelineById.get(r.release_id);
        const depRwy = tf?.dep_runway ? `/${tf.dep_runway}` : "";
        const destRwy = tf?.dest_runway ? `/${tf.dest_runway}` : "";
        const stdStr = tf && Number.isFinite(tf.std_utc_hr) ? ` \xB7 STD ${String(Math.floor(tf.std_utc_hr)).padStart(2, "0")}:${String(
          Math.round(tf.std_utc_hr % 1 * 60) % 60
        ).padStart(2, "0")}Z` : "";
        return `
                <tr>
                  <td><strong>${esc(r.flight_no)}</strong> <span class="mono-chip">v${r.version}</span></td>
                  <td>${esc(r.dep_icao)}${esc(depRwy)} \u2192 ${esc(r.dest_icao)}${esc(destRwy)}<span style="color:var(--ink-3);font-size:10.5px">${esc(stdStr)}</span></td>
                  <td>${esc(reg)}</td>
                  <td><span class="verdict-chip ${esc(r.decision)}">${esc(r.decision)}</span></td>
                  <td><span class="mono-chip">${esc(lc)}</span></td>
                  <td><span class="mono-chip">${esc(r.status)}</span></td>
                  <td>
                    <button type="button" class="btn btn-secondary btn-occ-signoff" data-rid="${esc(r.release_id)}" style="height:24px;padding:0 8px;font-size:11px">\u53CC\u7B7E / EFB</button>
                  </td>
                </tr>
              `;
      }).join("");
      const presetRows = state.workflows.map((wf) => {
        const b = _batchSummary[wf.id];
        const statusCell = b ? `<span class="verdict-chip ${esc(b.decision)}">${esc(b.decision)}</span> <span class="mono-chip">${b.ms}ms #${esc(b.hash.slice(0, 6))}</span>` : `<span class="mono-chip">STANDBY</span>`;
        return `
          <tr>
            <td><strong>${esc(wf.name)}</strong></td>
            <td style="color:var(--ink-2);font-size:11.5px">${esc(wf.description)}</td>
            <td>${statusCell}</td>
            <td>
              <button type="button" class="btn btn-primary btn-occ-load" data-wfid="${esc(wf.id)}" style="height:24px;padding:0 10px;font-size:11px">\u8FDB\u5165\u753B\u5E03</button>
            </td>
          </tr>
        `;
      }).join("");
      dom.occDeskBody.innerHTML = `
      <div style="display:grid;grid-template-columns:repeat(4,1fr);gap:10px;margin-bottom:12px">
        <div style="background:var(--bg-2);border:1px solid var(--line-1);border-radius:6px;padding:10px 12px;display:flex;flex-direction:column;gap:4px"><span style="font-size:11px;color:var(--ink-3)">\u5F52\u6863\u653E\u884C\u5355</span><span style="font-size:18px;font-weight:700;font-family:var(--mono)">${counts.total}</span></div>
        <div style="background:var(--bg-2);border:1px solid var(--line-1);border-radius:6px;padding:10px 12px;display:flex;flex-direction:column;gap:4px"><span style="font-size:11px;color:var(--ink-3)">GO / CAUTION</span><span style="font-size:18px;font-weight:700;font-family:var(--mono);color:var(--ok)">${counts.go} / ${counts.caution}</span></div>
        <div style="background:var(--bg-2);border:1px solid var(--line-1);border-radius:6px;padding:10px 12px;display:flex;flex-direction:column;gap:4px"><span style="font-size:11px;color:var(--ink-3)">NO-GO \u62E6\u622A</span><span style="font-size:18px;font-weight:700;font-family:var(--mono);color:var(--err)">${counts.nogo}</span></div>
        <div style="background:var(--bg-2);border:1px solid var(--line-1);border-radius:6px;padding:10px 12px;display:flex;flex-direction:column;gap:4px"><span style="font-size:11px;color:var(--ink-3)">\u5DF2\u5B8C\u6210\u53CC\u7B7E</span><span style="font-size:18px;font-weight:700;font-family:var(--mono);color:var(--accent)">${counts.jointReleased}</span></div>
      </div>

      ${alertBanner}

      <div class="ofp-section" style="margin-bottom:14px">
        <div class="ofp-section-head">
          <h4>OCC \u673A\u961F\u8FD0\u884C\u7518\u7279\u56FE (24H UTC Fleet Gantt \xB7 Database Release Ledger)</h4>
        </div>
        ${renderOccFleetGanttSvg(ganttFlights)}
      </div>

      ${renderBlastRadiusPanel()}

      <div class="ofp-section">
        <div class="ofp-section-head">
          <h4>OCC \u5F52\u6863\u653E\u884C\u4E0E\u8FD0\u884C\u961F\u5217 (Active Releases &amp; Lifecycle)</h4>
        </div>
        <div class="ofp-table-wrap">
          <table class="ofp-table">
            <thead>
              <tr><th>\u822A\u73ED / \u7248\u672C</th><th>\u822A\u6BB5</th><th>\u673A\u53F7</th><th>\u653E\u884C\u7ED3\u8BBA</th><th>\u8FD0\u884C\u6001</th><th>\u53CC\u7B7E\u72B6\u6001</th><th>\u64CD\u4F5C</th></tr>
            </thead>
            <tbody>${releaseRows}</tbody>
          </table>
        </div>
      </div>

      <div class="ofp-section" style="margin-top:14px">
        <div class="ofp-section-head" style="display:flex;justify-content:space-between;align-items:center">
          <h4>\u9884\u8BBE\u673A\u961F\u7B7E\u6D3E\u961F\u5217 (Preset Fleet Scenarios)</h4>
          <button type="button" id="btn-occ-batch-run" class="btn btn-primary" style="height:26px;padding:0 12px;font-size:11.5px">\u6279\u91CF\u89E3\u7B97\u5168\u90E8\u9884\u8BBE\u822A\u73ED</button>
        </div>
        <div class="ofp-table-wrap">
          <table class="ofp-table">
            <thead>
              <tr><th>\u573A\u666F\u540D\u79F0</th><th>\u4E1A\u52A1\u8BF4\u660E</th><th>\u6700\u65B0\u6279\u91CF\u89E3\u7B97\u7ED3\u8BBA</th><th>\u64CD\u4F5C</th></tr>
            </thead>
            <tbody>${presetRows}</tbody>
          </table>
        </div>
      </div>
    `;
      dom.occDeskBody.querySelectorAll(".btn-occ-signoff").forEach((btn) => {
        btn.addEventListener("click", () => {
          const rid = btn.dataset.rid;
          if (!rid || !_callbacks2) return;
          dom.occDeskBackdrop.hidden = true;
          void _callbacks2.onOpenReleaseSignoff(rid);
        });
      });
      dom.occDeskBody.querySelectorAll(".btn-occ-load").forEach((btn) => {
        btn.addEventListener("click", () => {
          const wfid = btn.dataset.wfid;
          if (!wfid || !_callbacks2) return;
          dom.occDeskBackdrop.hidden = true;
          dom.workflowSelect.value = wfid;
          void _callbacks2.onLoadPreset(wfid);
        });
      });
      const blastBtn = dom.occDeskBody.querySelector("#btn-run-blast");
      blastBtn?.addEventListener("click", async () => {
        const airport_icao = (dom.occDeskBody.querySelector("#blast-apt")?.value || "").trim().toUpperCase();
        const runway_ident = (dom.occDeskBody.querySelector("#blast-rwy")?.value || "").trim().toUpperCase();
        const aircraft_reg = (dom.occDeskBody.querySelector("#blast-reg")?.value || "").trim().toUpperCase();
        _lastBlastQuery = { airport_icao, runway_ident, aircraft_reg };
        blastBtn.disabled = true;
        blastBtn.textContent = "\u8BC4\u4F30\u4E2D...";
        try {
          _lastBlastResult = await computeBlastRadiusApi(_lastBlastQuery);
          toast(`\u7206\u70B8\u534A\u5F84\u8BC4\u4F30\u5B8C\u6210\uFF1A${_lastBlastResult.impacted_count} \u73ED\u53D7\u5F71\u54CD`, _lastBlastResult.impacted_count > 0 ? "info" : "success");
          await refreshOccDeskModal();
        } catch (err) {
          toast(`\u7206\u70B8\u534A\u5F84\u8BC4\u4F30\u5931\u8D25: ${err instanceof Error ? err.message : String(err)}`, "error");
          blastBtn.disabled = false;
          blastBtn.textContent = "\u8BC4\u4F30\u5F71\u54CD\u822A\u73ED";
        }
      });
      const batchBtn = dom.occDeskBody.querySelector("#btn-occ-batch-run");
      batchBtn?.addEventListener("click", async () => {
        batchBtn.disabled = true;
        batchBtn.textContent = "\u6279\u91CF\u89E3\u7B97\u4E2D...";
        try {
          for (const wfItem of state.workflows) {
            const wfDef = await fetchWorkflowById(wfItem.id);
            const res = await executeWorkflowApi(wfDef, false, false);
            const gate = Object.values(res.results || {}).find((r) => r.node_type === "ReleaseGate");
            const decision = String(gate?.ui?.decision || "OK");
            _batchSummary[wfItem.id] = {
              decision,
              ms: res.telemetry?.total_ms || 0,
              hash: res.telemetry?.audit_hash || ""
            };
          }
          toast(`OCC \u5E2D\u4F4D\u5DF2\u5B8C\u6210 ${state.workflows.length} \u4E2A\u822A\u73ED\u573A\u666F\u6279\u91CF\u89E3\u7B97`, "success");
          await refreshOccDeskModal();
        } catch (err) {
          toast(`\u6279\u91CF\u89E3\u7B97\u5931\u8D25: ${err instanceof Error ? err.message : String(err)}`, "error");
          batchBtn.disabled = false;
          batchBtn.textContent = "\u6279\u91CF\u89E3\u7B97\u5168\u90E8\u9884\u8BBE\u822A\u73ED";
        }
      });
    } catch (err) {
      dom.occDeskBody.innerHTML = `<div class="empty-state">\u52A0\u8F7D\u5931\u8D25\uFF1A${esc(err instanceof Error ? err.message : String(err))}</div>`;
    }
  }

  // src/geo_chart.ts
  function projectGeoBounds(points, width = 900, height = 380, pad = 36) {
    const valid = points.filter((p) => Number.isFinite(p.lat) && Number.isFinite(p.lon));
    if (valid.length === 0) {
      valid.push({ lat: 35, lon: 115 }, { lat: 30, lon: 122 });
    }
    const rawLons = valid.map((p) => p.lon);
    const crossesDateLine = Math.max(...rawLons) - Math.min(...rawLons) > 180;
    const normLon = (lon) => crossesDateLine && lon < 0 ? lon + 360 : lon;
    const lats = valid.map((p) => p.lat);
    const lons = valid.map((p) => normLon(p.lon));
    let minLat = Math.min(...lats);
    let maxLat = Math.max(...lats);
    let minLon = Math.min(...lons);
    let maxLon = Math.max(...lons);
    const latSpan = Math.max(maxLat - minLat, 3);
    const lonSpan = Math.max(maxLon - minLon, 4);
    minLat = Math.max(-85, minLat - latSpan * 0.22);
    maxLat = Math.min(85, maxLat + latSpan * 0.22);
    minLon = minLon - lonSpan * 0.16;
    maxLon = maxLon + lonSpan * 0.16;
    const midLatRad = (minLat + maxLat) / 2 * Math.PI / 180;
    const cosLat = Math.max(0.25, Math.cos(midLatRad));
    const geoW = (maxLon - minLon) * cosLat;
    const geoH = maxLat - minLat;
    const availW = Math.max(100, width - pad * 2);
    const availH = Math.max(100, height - pad * 2);
    const scale = Math.min(availW / Math.max(geoW, 0.1), availH / Math.max(geoH, 0.1));
    const usedW = geoW * scale;
    const usedH = geoH * scale;
    const offsetX = (width - usedW) / 2;
    const offsetY = (height - usedH) / 2;
    return {
      width,
      height,
      crossesDateLine,
      minLat,
      maxLat,
      minLon,
      maxLon,
      midLatRad,
      normLon,
      project: (lat, lon) => ({
        x: offsetX + (normLon(lon) - minLon) * cosLat * scale,
        y: offsetY + (maxLat - lat) * scale
      })
    };
  }
  function buildGeodesicCirclePoints(centerLat, centerLon, radiusNm, segments = 48) {
    const R_NM = 3440.065;
    const angDist = radiusNm / R_NM;
    const lat1 = centerLat * Math.PI / 180;
    const lon1 = centerLon * Math.PI / 180;
    const pts = [];
    for (let i = 0; i <= segments; i++) {
      const brng = 2 * Math.PI * i / segments;
      const sinLat2 = Math.sin(lat1) * Math.cos(angDist) + Math.cos(lat1) * Math.sin(angDist) * Math.cos(brng);
      const lat2 = Math.asin(Math.max(-1, Math.min(1, sinLat2)));
      const lon2 = lon1 + Math.atan2(
        Math.sin(brng) * Math.sin(angDist) * Math.cos(lat1),
        Math.cos(angDist) - Math.sin(lat1) * Math.sin(lat2)
      );
      let lonDeg = lon2 * 180 / Math.PI;
      if (lonDeg > 180) lonDeg -= 360;
      if (lonDeg < -180) lonDeg += 360;
      pts.push({ lat: lat2 * 180 / Math.PI, lon: lonDeg });
    }
    return pts;
  }
  function buildWindBarbPath(cx, cy, windSpeedKt, windDirFromDeg, staffLen = 22) {
    const spd = Math.max(0, Math.round(windSpeedKt / 5) * 5);
    if (spd < 5) {
      return "";
    }
    const rad = windDirFromDeg * Math.PI / 180;
    const dx = Math.sin(rad);
    const dy = -Math.cos(rad);
    const px = Math.cos(rad);
    const py = Math.sin(rad);
    const tipX = cx + dx * staffLen;
    const tipY = cy + dy * staffLen;
    const parts = [`M ${cx.toFixed(1)} ${cy.toFixed(1)} L ${tipX.toFixed(1)} ${tipY.toFixed(1)}`];
    let rem = spd;
    let pos = staffLen;
    const step = 3.8;
    const fullLen = 8;
    const halfLen = 4.4;
    while (rem >= 50 && pos > 5) {
      const x1 = cx + dx * pos;
      const y1 = cy + dy * pos;
      const x2 = cx + dx * (pos - step) + px * fullLen;
      const y2 = cy + dy * (pos - step) + py * fullLen;
      const x3 = cx + dx * (pos - step * 1.6);
      const y3 = cy + dy * (pos - step * 1.6);
      parts.push(`M ${x1.toFixed(1)} ${y1.toFixed(1)} L ${x2.toFixed(1)} ${y2.toFixed(1)} L ${x3.toFixed(1)} ${y3.toFixed(1)} Z`);
      rem -= 50;
      pos -= step * 2;
    }
    while (rem >= 10 && pos > 3) {
      const bx = cx + dx * pos;
      const by = cy + dy * pos;
      const ex = bx + px * fullLen + dx * 1.8;
      const ey = by + py * fullLen + dy * 1.8;
      parts.push(`M ${bx.toFixed(1)} ${by.toFixed(1)} L ${ex.toFixed(1)} ${ey.toFixed(1)}`);
      rem -= 10;
      pos -= step;
    }
    if (rem >= 5 && pos > 2) {
      const bx = cx + dx * pos;
      const by = cy + dy * pos;
      const ex = bx + px * halfLen + dx * 1;
      const ey = by + py * halfLen + dy * 1;
      parts.push(`M ${bx.toFixed(1)} ${by.toFixed(1)} L ${ex.toFixed(1)} ${ey.toFixed(1)}`);
    }
    return parts.join(" ");
  }
  function renderInteractive2DChartSvg(ofp, toggles, viewZoom = 1, panX = 0, panY = 0) {
    const W = 900;
    const H = 376;
    const nav = ofp.navlog || [];
    const basePts = nav.map((n) => ({ lat: n.lat, lon: n.lon }));
    if (ofp.dep) basePts.push({ lat: ofp.dep.lat, lon: ofp.dep.lon });
    if (ofp.dest) basePts.push({ lat: ofp.dest.lat, lon: ofp.dest.lon });
    if (ofp.altn) basePts.push({ lat: ofp.altn.lat, lon: ofp.altn.lon });
    if (ofp.altn2) basePts.push({ lat: ofp.altn2.lat, lon: ofp.altn2.lon });
    const proj = projectGeoBounds(basePts, W, H, 38);
    let gratSvg = "";
    if (toggles.graticule) {
      const latStep = proj.maxLat - proj.minLat > 25 ? 10 : 5;
      const lonStep = proj.maxLon - proj.minLon > 45 ? 15 : 5;
      const lines = [];
      const latStart = Math.ceil(proj.minLat / latStep) * latStep;
      for (let la = latStart; la <= proj.maxLat; la += latStep) {
        const p1 = proj.project(la, proj.minLon);
        const p2 = proj.project(la, proj.maxLon);
        lines.push(
          `<line x1="0" y1="${p1.y.toFixed(1)}" x2="${W}" y2="${p2.y.toFixed(1)}" stroke="rgba(44,58,80,0.45)" stroke-width="0.8" stroke-dasharray="3 4" />`,
          `<text x="8" y="${(p1.y - 3).toFixed(1)}" fill="#52657d" font-size="8.5" font-family="JetBrains Mono">${Math.abs(la)}\xB0${la >= 0 ? "N" : "S"}</text>`
        );
      }
      const lonStart = Math.ceil(proj.minLon / lonStep) * lonStep;
      for (let lo = lonStart; lo <= proj.maxLon; lo += lonStep) {
        const dispLon = lo > 180 ? lo - 360 : lo;
        const p1 = proj.project(proj.minLat, dispLon);
        lines.push(
          `<line x1="${p1.x.toFixed(1)}" y1="0" x2="${p1.x.toFixed(1)}" y2="${H}" stroke="rgba(44,58,80,0.45)" stroke-width="0.8" stroke-dasharray="3 4" />`,
          `<text x="${(p1.x + 3).toFixed(1)}" y="${H - 7}" fill="#52657d" font-size="8.5" font-family="JetBrains Mono">${Math.abs(dispLon)}\xB0${dispLon >= 0 ? "E" : "W"}</text>`
        );
      }
      gratSvg = `<g class="geo-layer-graticule">${lines.join("")}</g>`;
    }
    const COASTLINES = [
      // China East Coast + Bohai + South China Sea
      [[40, 124.2], [38.9, 121.6], [39, 117.8], [37.5, 122.1], [35.5, 119.6], [31.2, 121.9], [28, 121.2], [24.5, 118.1], [22.3, 114.2], [20, 110.3]],
      // Korean Peninsula
      [[39.8, 124.4], [37.5, 126.4], [34.8, 126.4], [35.1, 129.1], [38.5, 128.4], [40.2, 128.9]],
      // Japan Honshu / Hokkaido / Kyushu
      [[31.5, 130.5], [33.8, 130.9], [34.6, 135.5], [35.6, 139.8], [38.3, 141], [41.4, 141.4], [43.2, 145.6], [45.4, 141.9], [41.8, 140.1], [37.9, 139], [35.5, 133.2], [33.5, 130.2]],
      // Kamchatka & Aleutian Arc
      [[51, 156.7], [53, 158.7], [56.5, 162.5], [60, 165]],
      [[52.8, 173], [51.9, -176.6], [53.9, -166.5], [55.2, -162.7], [59.8, -151.8], [61.2, -149.9], [60.5, -145.7], [58.3, -134.4]],
      // North America West Coast (BC -> California)
      [[54.3, -130.3], [49.2, -123.1], [47.6, -122.4], [42, -124.3], [37.8, -122.5], [34, -118.5], [32.7, -117.2]]
    ];
    let coastSvg = "";
    if (toggles.graticule) {
      const cEls = [];
      for (const seg of COASTLINES) {
        const projected = seg.map(([la, lo]) => proj.project(la, lo));
        const inView = projected.some((q) => q.x >= -80 && q.x <= W + 80 && q.y >= -80 && q.y <= H + 80);
        if (!inView) continue;
        const pts = projected.map((q) => `${q.x.toFixed(1)},${q.y.toFixed(1)}`).join(" ");
        cEls.push(`<polyline points="${pts}" fill="none" stroke="rgba(100,116,139,0.28)" stroke-width="1.1" stroke-linejoin="round" />`);
      }
      coastSvg = `<g class="geo-layer-coast">${cEls.join("")}</g>`;
    }
    const KNOWN_ETOPS_APTS = {
      ZBAA: { lat: 40.0799, lon: 116.6031 },
      ZSPD: { lat: 31.1443, lon: 121.8083 },
      RJAA: { lat: 35.7647, lon: 140.3864 },
      RJCC: { lat: 42.7752, lon: 141.6923 },
      UHPP: { lat: 53.1679, lon: 158.4539 },
      PADK: { lat: 51.878, lon: -176.646 },
      PANC: { lat: 61.1744, lon: -149.9964 },
      CYVR: { lat: 49.1967, lon: -123.1815 },
      KSEA: { lat: 47.4502, lon: -122.3088 },
      KSFO: { lat: 37.6213, lon: -122.379 }
    };
    let ringsSvg = "";
    if (toggles.etopsRings) {
      const ringEls = [];
      const etopsRule = ofp.etp?.etops_rule_min || 0;
      if (etopsRule > 0 && ofp.etp) {
        const rNm = Math.round(etopsRule / 60 * (ofp.etp.oei_tas_kt || 390));
        const anchors = [];
        if (Array.isArray(ofp.etp.etops_alternates) && ofp.etp.etops_alternates.length > 0) {
          anchors.push(...ofp.etp.etops_alternates);
        } else if (ofp.etp.etp_pair) {
          const pairCodes = ofp.etp.etp_pair.split(/[^A-Z0-9]+/).map((s) => s.trim().toUpperCase()).filter((s) => s.length === 4);
          for (const code of pairCodes) {
            const fromNav = nav.find((n) => n.fix.toUpperCase() === code);
            if (fromNav) {
              anchors.push({ icao: code, lat: fromNav.lat, lon: fromNav.lon });
            } else if (KNOWN_ETOPS_APTS[code]) {
              anchors.push({ icao: code, ...KNOWN_ETOPS_APTS[code] });
            }
          }
        }
        if (anchors.length === 0) {
          if (ofp.dep) anchors.push(ofp.dep);
          if (ofp.dest) anchors.push(ofp.dest);
        }
        for (const a of anchors) {
          const ringPts = buildGeodesicCirclePoints(a.lat, a.lon, Math.min(rNm, 1350), 48).map((pt) => {
            const q = proj.project(pt.lat, pt.lon);
            return `${q.x.toFixed(1)},${q.y.toFixed(1)}`;
          }).join(" ");
          const pc = proj.project(a.lat, a.lon);
          ringEls.push(
            `<polyline points="${ringPts}" fill="rgba(245,158,11,0.04)" stroke="rgba(245,158,11,0.55)" stroke-width="1.2" stroke-dasharray="6 4" />`,
            `<circle cx="${pc.x.toFixed(1)}" cy="${pc.y.toFixed(1)}" r="3" fill="#f59e0b" />`,
            `<text x="${(pc.x + 6).toFixed(1)}" y="${(pc.y + 3).toFixed(1)}" fill="#fbbf24" font-size="8" font-family="JetBrains Mono">ETOPS ${esc(a.icao)}</text>`
          );
        }
      }
      if (ofp.dest) {
        const altnPts = buildGeodesicCirclePoints(ofp.dest.lat, ofp.dest.lon, 200, 40).map((pt) => {
          const q = proj.project(pt.lat, pt.lon);
          return `${q.x.toFixed(1)},${q.y.toFixed(1)}`;
        }).join(" ");
        ringEls.push(
          `<polyline points="${altnPts}" fill="rgba(251,146,60,0.04)" stroke="rgba(251,146,60,0.45)" stroke-width="1.1" stroke-dasharray="4 4" />`
        );
      }
      ringsSvg = `<g class="geo-layer-rings">${ringEls.join("")}</g>`;
    }
    let hazardsSvg = "";
    if (toggles.hazards) {
      const drawPolyList = (list, fill, stroke, tagPrefix) => (list || []).map((item) => {
        const poly = item.polygon || [];
        if (poly.length < 3) return "";
        const projected = poly.map((p) => proj.project(p.lat, p.lon));
        const inView = projected.some(
          (q) => q.x >= -120 && q.x <= W + 120 && q.y >= -120 && q.y <= H + 120
        );
        if (!inView) return "";
        const ptsStr = projected.map((q) => `${q.x.toFixed(1)},${q.y.toFixed(1)}`).join(" ");
        const cx = projected.reduce((s, q) => s + q.x, 0) / projected.length;
        const cy = projected.reduce((s, q) => s + q.y, 0) / projected.length;
        const lbl = item.hazard ? `${tagPrefix} ${item.hazard}` : `${tagPrefix} ${item.id || ""}`;
        return `
            <polygon points="${ptsStr}" fill="${fill}" stroke="${stroke}" stroke-width="1.2" stroke-dasharray="4 2" />
            <text x="${cx.toFixed(1)}" y="${cy.toFixed(1)}" fill="${stroke}" font-size="8.5" font-weight="700" font-family="JetBrains Mono" text-anchor="middle">${esc(lbl.trim())}</text>
          `;
      }).join("");
      const restSvg = drawPolyList(
        ofp.restricted_for_map,
        "rgba(239,68,68,0.16)",
        "#f87171",
        "R:"
      );
      const sigSvg = drawPolyList(
        ofp.sigmets_for_map,
        "rgba(245,158,11,0.15)",
        "#fbbf24",
        "SIGMET"
      );
      hazardsSvg = `<g class="geo-layer-hazards">${restSvg}${sigSvg}</g>`;
    }
    const routePts = nav.map((lg) => ({ lg, ...proj.project(lg.lat, lg.lon) }));
    const routeLine = routePts.map((p) => `${p.x.toFixed(1)},${p.y.toFixed(1)}`).join(" ");
    let altnVecs = "";
    if (ofp.dest && ofp.altn) {
      const pD = proj.project(ofp.dest.lat, ofp.dest.lon);
      const pA1 = proj.project(ofp.altn.lat, ofp.altn.lon);
      altnVecs += `
      <line x1="${pD.x.toFixed(1)}" y1="${pD.y.toFixed(1)}" x2="${pA1.x.toFixed(1)}" y2="${pA1.y.toFixed(1)}" stroke="#fb923c" stroke-width="1.6" stroke-dasharray="5 4" />
      <circle cx="${pA1.x.toFixed(1)}" cy="${pA1.y.toFixed(1)}" r="4.5" fill="#fb923c" stroke="#090c11" stroke-width="1.4" />
      <text x="${(pA1.x + 8).toFixed(1)}" y="${(pA1.y + 3).toFixed(1)}" fill="#fb923c" font-size="9.5" font-weight="700" font-family="JetBrains Mono">ALTN1 ${esc(ofp.altn.icao)}</text>
    `;
    }
    if (ofp.dest && ofp.altn2) {
      const pD = proj.project(ofp.dest.lat, ofp.dest.lon);
      const pA2 = proj.project(ofp.altn2.lat, ofp.altn2.lon);
      altnVecs += `
      <line x1="${pD.x.toFixed(1)}" y1="${pD.y.toFixed(1)}" x2="${pA2.x.toFixed(1)}" y2="${pA2.y.toFixed(1)}" stroke="#f59e0b" stroke-width="1.4" stroke-dasharray="3 3" />
      <circle cx="${pA2.x.toFixed(1)}" cy="${pA2.y.toFixed(1)}" r="4" fill="#f59e0b" stroke="#090c11" stroke-width="1.2" />
      <text x="${(pA2.x + 8).toFixed(1)}" y="${(pA2.y + 3).toFixed(1)}" fill="#f59e0b" font-size="9" font-weight="700" font-family="JetBrains Mono">ALTN2 ${esc(ofp.altn2.icao)}</text>
    `;
    }
    let barbsSvg = "";
    const wptsSvg = routePts.map((p, idx) => {
      const isEnd = idx === 0 || idx === routePts.length - 1;
      const fill = idx === 0 ? "#10b981" : idx === routePts.length - 1 ? "#38bdf8" : "#93c5fd";
      const lg = p.lg;
      if (toggles.windBarbs && !isEnd) {
        const hasTrueVec = Number.isFinite(lg.wind_speed_kt) && Number.isFinite(lg.wind_dir_deg);
        const barbSpd = hasTrueVec ? Number(lg.wind_speed_kt) : Math.abs(lg.wind_comp || 0);
        const fromDir = hasTrueVec ? Number(lg.wind_dir_deg) : lg.wind_comp < 0 ? lg.trk : (lg.trk + 180) % 360;
        if (barbSpd >= 5) {
          const barbD = buildWindBarbPath(p.x, p.y, barbSpd, fromDir, 22);
          if (barbD) {
            barbsSvg += `<path d="${barbD}" fill="none" stroke="#38bdf8" stroke-width="1.35" opacity="0.88" />`;
          }
        }
      }
      const windLabel = Number.isFinite(lg.wind_dir_deg) && Number.isFinite(lg.wind_speed_kt) ? `${String(Math.round(Number(lg.wind_dir_deg))).padStart(3, "0")}\xB0/${Math.round(Number(lg.wind_speed_kt))}kt (${lg.wind_comp >= 0 ? "+" : ""}${lg.wind_comp}kt)` : `${lg.wind_comp >= 0 ? "+" : ""}${lg.wind_comp}kt`;
      const tipText = `${lg.fix} \xB7 ${lg.airway} (${lg.path_terminator || "TF"}) \xB7 FL${lg.fl} \xB7 TT ${String(lg.trk).padStart(3, "0")}\xB0/MT ${String(lg.mag_trk ?? lg.trk).padStart(3, "0")}\xB0 \xB7 Wind ${windLabel} \xB7 EFOB ${lg.efob_kg}kg`;
      const showLbl = toggles.labels && (isEnd || routePts.length <= 12 || idx % 2 === 0);
      const lblY = idx === 0 ? p.y - 10 : idx === routePts.length - 1 ? p.y - 10 : p.y + (idx % 2 === 0 ? -9 : 15);
      return `
        <g class="geo-wpt-hit" data-tip="${esc(tipText)}">
          <circle cx="${p.x.toFixed(1)}" cy="${p.y.toFixed(1)}" r="${isEnd ? 5.5 : 3.6}" fill="${fill}" stroke="#090c11" stroke-width="1.5" />
          ${showLbl ? `<text x="${p.x.toFixed(1)}" y="${lblY.toFixed(1)}" fill="${isEnd ? "#edf2f7" : "#9aa8bc"}" font-size="${isEnd ? 10.5 : 8.5}" font-weight="${isEnd ? 700 : 600}" font-family="JetBrains Mono" text-anchor="middle">${esc(lg.fix)}</text>` : ""}
        </g>
      `;
    }).join("");
    let etpSvg = "";
    if (ofp.etp && Number.isFinite(ofp.etp.etp_lat) && Number.isFinite(ofp.etp.etp_lon)) {
      const pe = proj.project(ofp.etp.etp_lat, ofp.etp.etp_lon);
      const etpTip = `ETP (${ofp.etp.etp_pair}) \xB7 ${ofp.etp.etp_divert_min}m \xB7 CFS ${ofp.etp.cfs_fuel_required_kg}kg (${ofp.etp.cfs_governing_scenario || "OEI"})`;
      etpSvg = `
      <g class="geo-wpt-hit" data-tip="${esc(etpTip)}">
        <polygon points="${pe.x.toFixed(1)},${(pe.y - 6.5).toFixed(1)} ${(pe.x + 6.5).toFixed(1)},${pe.y.toFixed(1)} ${pe.x.toFixed(1)},${(pe.y + 6.5).toFixed(1)} ${(pe.x - 6.5).toFixed(1)},${pe.y.toFixed(1)}" fill="#f59e0b" stroke="#090c11" stroke-width="1.4" />
        <rect x="${(pe.x - 42).toFixed(1)}" y="${(pe.y - 23).toFixed(1)}" width="84" height="14" rx="3" fill="rgba(9,12,17,0.88)" stroke="#f59e0b" stroke-width="0.8" />
        <text x="${pe.x.toFixed(1)}" y="${(pe.y - 13).toFixed(1)}" fill="#fcd34d" font-size="8.5" font-weight="700" font-family="JetBrains Mono" text-anchor="middle">ETP ${ofp.etp.etp_divert_min}m</text>
      </g>
    `;
    }
    const tf = `translate(${panX.toFixed(1)} ${panY.toFixed(1)}) scale(${viewZoom.toFixed(3)})`;
    return `
    <svg class="geo-svg" viewBox="0 0 ${W} ${H}" role="img" aria-label="Interactive 2D Geographic Dispatch Map">
      <rect width="${W}" height="${H}" rx="4" fill="#080c12" />
      <g class="geo-viewport-g" transform="${tf}">
        ${gratSvg}
        ${coastSvg}
        ${ringsSvg}
        ${hazardsSvg}
        ${altnVecs}
        <polyline points="${routeLine}" fill="none" stroke="#38bdf8" stroke-width="2.4" stroke-linejoin="round" />
        <g class="geo-layer-barbs">${barbsSvg}</g>
        ${wptsSvg}
        ${etpSvg}
      </g>
    </svg>
  `;
  }
  function mountInteractive2DChart(container, ofp) {
    const toggles = {
      graticule: true,
      etopsRings: true,
      hazards: true,
      windBarbs: true,
      labels: true
    };
    let zoom = 1;
    let panX = 0;
    let panY = 0;
    let dragging = false;
    let dragStart = { x: 0, y: 0, px: 0, py: 0 };
    const rerouteNote = ofp.avoidance_applied ? `<span class="tag-chip ok">4D AUTO-REROUTED</span>` : `<span class="tag-chip live">${esc(ofp.airspace_system || "RVSM")}</span>`;
    container.innerHTML = `
    <div class="geo-chart-wrap">
      <div class="geo-toolbar">
        <div class="geo-toolbar-left">
          <strong>2D Interactive Dispatch Chart</strong>
          ${rerouteNote}
          <span class="mono-chip">FIRs: ${esc((ofp.firs_crossed || []).join(" \u2192 ") || "-")}</span>
          <span class="mono-chip">OVERFLIGHT $${Number(ofp.overflight_fee_usd || 0).toFixed(0)}</span>
        </div>
        <div class="geo-toolbar-right">
          <button type="button" class="geo-layer-btn is-active" data-layer="hazards">SIGMET / R-Zone</button>
          <button type="button" class="geo-layer-btn is-active" data-layer="etopsRings">ETOPS / ALTN Rings</button>
          <button type="button" class="geo-layer-btn is-active" data-layer="windBarbs">Wind Barbs</button>
          <button type="button" class="geo-layer-btn is-active" data-layer="graticule">Grid</button>
          <span class="hud-sep"></span>
          <button type="button" class="geo-zoom-btn" data-zoom="out">\u2212</button>
          <button type="button" class="geo-zoom-btn" data-zoom="reset">100%</button>
          <button type="button" class="geo-zoom-btn" data-zoom="in">+</button>
        </div>
      </div>
      <div class="geo-stage">
        <div class="geo-svg-host"></div>
        <div class="geo-tooltip" hidden></div>
      </div>
      <div class="geo-legend">
        <span><i class="swatch" style="background:#38bdf8"></i>ATS 4D A* Route &amp; Wind Barbs</span>
        <span><i class="swatch" style="background:#fb923c"></i>Alternate Vector &amp; 200NM Ring</span>
        <span><i class="swatch" style="background:#f59e0b"></i>ETP &amp; ETOPS Coverage Circle</span>
        <span><i class="swatch" style="background:#fbbf24"></i>4D NOAA SIGMET</span>
        <span><i class="swatch" style="background:#f87171"></i>4D Restricted Airspace</span>
      </div>
    </div>
  `;
    const host = container.querySelector(".geo-svg-host");
    const tip = container.querySelector(".geo-tooltip");
    const stage = container.querySelector(".geo-stage");
    const redraw = () => {
      host.innerHTML = renderInteractive2DChartSvg(ofp, toggles, zoom, panX, panY);
      const resetBtn = container.querySelector('[data-zoom="reset"]');
      if (resetBtn) resetBtn.textContent = `${Math.round(zoom * 100)}%`;
      host.querySelectorAll(".geo-wpt-hit").forEach((g) => {
        g.addEventListener("mouseenter", () => {
          tip.textContent = g.dataset.tip || "";
          tip.hidden = !tip.textContent;
        });
        g.addEventListener("mouseleave", () => {
          tip.hidden = true;
        });
      });
    };
    container.querySelectorAll(".geo-layer-btn").forEach((btn) => {
      btn.addEventListener("click", () => {
        const k = btn.dataset.layer;
        toggles[k] = !toggles[k];
        btn.classList.toggle("is-active", toggles[k]);
        redraw();
      });
    });
    container.querySelectorAll(".geo-zoom-btn").forEach((btn) => {
      btn.addEventListener("click", () => {
        const act = btn.dataset.zoom;
        if (act === "in") zoom = Math.min(3.5, zoom * 1.25);
        else if (act === "out") zoom = Math.max(0.65, zoom / 1.25);
        else {
          zoom = 1;
          panX = 0;
          panY = 0;
        }
        redraw();
      });
    });
    stage.addEventListener(
      "wheel",
      (e) => {
        e.preventDefault();
        zoom = e.deltaY < 0 ? Math.min(3.5, zoom * 1.12) : Math.max(0.65, zoom / 1.12);
        redraw();
      },
      { passive: false }
    );
    stage.addEventListener("mousedown", (e) => {
      dragging = true;
      dragStart = { x: e.clientX, y: e.clientY, px: panX, py: panY };
    });
    stage.addEventListener("mousemove", (e) => {
      if (!dragging) return;
      panX = dragStart.px + (e.clientX - dragStart.x);
      panY = dragStart.py + (e.clientY - dragStart.y);
      const vp = host.querySelector(".geo-viewport-g");
      if (vp) vp.setAttribute("transform", `translate(${panX.toFixed(1)} ${panY.toFixed(1)}) scale(${zoom.toFixed(3)})`);
    });
    window.addEventListener("mouseup", () => {
      dragging = false;
    });
    redraw();
  }

  // src/ofp_modal.ts
  var _cb = {
    onReloadAndRecompute: async () => {
    },
    onOpenReleasesWithId: () => {
    }
  };
  function initOfpModalCallbacks(cb) {
    _cb = cb;
  }
  function openOfpModal(nodeId = null) {
    const res = findOfpResult(nodeId);
    if (!res?.ui) {
      toast("\u8BF7\u5148\u6267\u884C\u5305\u542B OFP \u653E\u884C\u5355\u7F16\u8BD1\u8282\u70B9\u7684\u5DE5\u4F5C\u6D41", "error");
      return;
    }
    state.activeOfpNodeId = res.node_id;
    renderOfpModalContent(res.ui);
    getDom().ofpBackdrop.hidden = false;
  }
  async function archiveCurrentRelease() {
    const res = findOfpResult(state.activeOfpNodeId);
    if (!res?.ui) {
      toast("\u5F53\u524D\u65E0\u53EF\u5F52\u6863\u7684 OFP \u653E\u884C\u5355", "error");
      return;
    }
    const ofp = res.ui;
    const auditHash = ofp.audit_hash || state.telemetry?.audit_hash || "UNEXECUTED";
    const btn = getDom().btnSaveRelease;
    btn.disabled = true;
    const origText = btn.textContent || "\u5F52\u6863\u653E\u884C\u5355";
    btn.textContent = "\u5F52\u6863\u4E2D...";
    try {
      const resp = await saveReleaseApi({
        workflow: state.workflow,
        ofp_release: ofp,
        provenance_ledger: ofp.provenance_ledger || state.provenanceLedger,
        audit_hash: auditHash,
        reference_utc: ofp.reference_utc || state.referenceUtc
      });
      const rel = resp.release;
      toast(`\u5DF2\u5F52\u6863 ${rel.flight_no} v${rel.version} (#${rel.audit_hash.slice(0, 8)})`, "success", 3600);
      getDom().ofpBackdrop.hidden = true;
      _cb.onOpenReleasesWithId(rel.release_id);
    } catch (err) {
      toast(err instanceof Error ? err.message : String(err), "error", 4500);
    } finally {
      btn.disabled = false;
      btn.textContent = origText;
    }
  }
  function renderOfpModalContent(ofp) {
    const dom = getDom();
    dom.ofpModalBadge.className = `verdict-chip ${ofp.decision}`;
    dom.ofpModalBadge.textContent = ofp.decision;
    const altnLabel = ofp.altn2_icao ? `${ofp.altn_icao}/${ofp.altn2_icao}` : ofp.altn_icao;
    dom.ofpModalTitle.textContent = `${ofp.flight_no} \xB7 ${ofp.dep_icao} -> ${ofp.dest_icao} (ALTN ${altnLabel}) \xB7 ${ofp.aircraft_code}`;
    if (state.ofpViewMode === "raw") {
      dom.ofpModalBody.innerHTML = `<pre class="ofp-raw-pre">${esc(ofp.ofp_text)}</pre>`;
      return;
    }
    if (state.ofpViewMode === "geomap") {
      renderGeoMapView(ofp);
      return;
    }
    if (state.ofpViewMode === "fpl") {
      renderIcaoFplView(ofp);
      return;
    }
    if (state.ofpViewMode === "provenance") {
      renderProvenanceView(ofp);
      return;
    }
    const eh = Math.floor(ofp.eet_min / 60);
    const em = ofp.eet_min % 60;
    const navRows = (ofp.navlog || []).map((lg) => {
      const ch = Math.floor(lg.cum_min / 60);
      const cm = lg.cum_min % 60;
      const moraFl = lg.mora_ft ? `${Math.round(lg.mora_ft / 100)}` : "-";
      const mt = lg.mag_trk ?? lg.trk;
      return `
        <tr>
          <td><strong>${esc(lg.fix)}</strong></td>
          <td>${esc(lg.airway)}</td>
          <td>${esc(lg.path_terminator || "TF")}</td>
          <td>FL${String(lg.fl).padStart(3, "0")}</td>
          <td>${String(lg.trk).padStart(3, "0")}/${String(mt).padStart(3, "0")}\xB0</td>
          <td>${lg.wind_comp >= 0 ? "+" : ""}${lg.wind_comp}kt</td>
          <td>${lg.tas}</td>
          <td>${lg.gs}</td>
          <td>${moraFl}</td>
          <td>${lg.leg_nm.toFixed(1)}</td>
          <td>${lg.rem_nm.toFixed(1)}</td>
          <td>${lg.leg_min}m</td>
          <td>${String(ch).padStart(2, "0")}:${String(cm).padStart(2, "0")}</td>
          <td>${lg.leg_burn_kg}</td>
          <td><strong>${lg.efob_kg}</strong></td>
        </tr>`;
    }).join("");
    const auditCards = (ofp.checks || []).map(
      (c) => `
      <div class="audit-item ${esc(c.status)}">
        <div style="display:flex;justify-content:space-between;font-family:var(--mono);font-size:10.5px;font-weight:700">
          <span>${esc(c.code)} \xB7 ${esc(c.title)}</span><span>${esc(c.status)}</span>
        </div>
        <div style="font-size:11px;color:var(--ink-2);margin-top:3px">${esc(c.detail)}</div>
      </div>
    `
    ).join("");
    const flDisp = ofp.flight_level_label || `FL${ofp.effective_fl}`;
    const stepStr = ofp.step_climb?.step_climb_recommended ? `${flDisp}\u2192FL${ofp.step_climb.step_fl}` : `${flDisp} / M${ofp.cruise_mach.toFixed(2)}`;
    const saveTotal = Number(ofp.step_climb?.est_fuel_saved_kg || 0) + Number(ofp.redispatch_saved_kg || 0);
    const cc = ofp.coupled_convergence;
    const ccText = cc ? `${cc.iterations} IT \xB7 ${cc.branches_evaluated ?? 1}B \xB7 \u0394${cc.delta_tow_kg}kg` : "";
    const dpFix = ofp.redispatch_dp?.optimal_dp_fix;
    dom.ofpModalBody.innerHTML = `
    <div class="meta-ribbon">
      <span>REF UTC: <strong>${esc(ofp.reference_utc || ofp.generated_utc || "-")}</strong></span>
      <span>ROUTE (4D A*): <strong>${esc(ofp.airway_spec || "DCT")}</strong></span>
      <span>MODEL: <strong>${esc(ofp.perf_model_source || "BADA4_TEM")}</strong></span>
      <span>AIRSPACE: <strong>${esc(ofp.airspace_system || "RVSM")}</strong></span>
      <span>FEE: <strong>$${Number(ofp.overflight_fee_usd || 0).toFixed(0)}</strong></span>
      ${ofp.block_fuel_volume_l ? `<span>FUEL VOL: <strong>${ofp.block_fuel_volume_l}L @${ofp.fuel_density_kg_l ?? 0.804}</strong></span>` : ""}
      ${dpFix ? `<span>DP OPT: <strong>${esc(dpFix)}</strong></span>` : ""}
      ${ccText ? `<span>COUPLED: <strong>${esc(ccText)}</strong></span>` : ""}
      <span>AUDIT: <strong>#${esc((ofp.audit_hash || state.telemetry?.audit_hash || "-").slice(0, 8))}</strong></span>
    </div>
    <div class="summary-strip">
      <div class="summary-box"><div class="kpi-k">CRUISE PROFILE</div><div class="kpi-v">${esc(stepStr)}</div></div>
      <div class="summary-box"><div class="kpi-k">EET / DIST</div><div class="kpi-v">${String(eh).padStart(2, "0")}:${String(em).padStart(2, "0")} \xB7 ${Math.round(ofp.route_dist_nm)}NM</div></div>
      <div class="summary-box"><div class="kpi-k">BLOCK FUEL</div><div class="kpi-v">${ofp.block_fuel_kg} kg</div></div>
      <div class="summary-box"><div class="kpi-k">TRIP ${saveTotal > 0 ? `(OPT -${saveTotal}kg)` : "FUEL"}</div><div class="kpi-v">${ofp.trip_fuel_kg} kg</div></div>
      <div class="summary-box"><div class="kpi-k">TOW / MID CG</div><div class="kpi-v">${ofp.tow_mac}% / ${ofp.mid_cruise_mac ?? ofp.tow_mac}%</div></div>
      <div class="summary-box"><div class="kpi-k">UNDERLOAD</div><div class="kpi-v">${ofp.underload_kg >= 0 ? "+" : ""}${ofp.underload_kg} kg</div></div>
    </div>
    ${buildVerticalProfileSvg(ofp)}
    <div class="table-scroll">
      <div class="insp-card-head">Navigation Log (ARINC 424-20 Path Terminators \xB7 WMM-2025 TT/MT \xB7 MORA &amp; EFOB)</div>
      <table class="navlog-table">
        <thead>
          <tr><th>FIX</th><th>AWY</th><th>PT</th><th>FL</th><th>TT/MT</th><th>WIND</th><th>TAS</th><th>GS</th><th>MORA</th><th>DIST</th><th>REM</th><th>ETE</th><th>CUM</th><th>BURN</th><th>EFOB</th></tr>
        </thead>
        <tbody>${navRows}</tbody>
      </table>
    </div>
    <div>
      <div class="insp-card-head">Regulatory &amp; Operational Release Audit (${esc(ofp.verdict)} \xB7 ${(ofp.checks || []).length} Checks)</div>
      <div class="audit-grid">${auditCards}</div>
    </div>
  `;
  }
  function renderGeoMapView(ofp) {
    const dom = getDom();
    dom.ofpModalBody.innerHTML = `<div id="geo-map-mount"></div>`;
    const mount = document.getElementById("geo-map-mount");
    if (mount) {
      mountInteractive2DChart(mount, ofp);
    }
  }
  function renderIcaoFplView(ofp) {
    const dom = getDom();
    const items = ofp.fpl_items || {};
    const itemRows = [
      ["Item 7 \xB7 Aircraft ID", items.item7 || ofp.flight_no],
      ["Item 8 \xB7 Flight Rules / Type", items.item8 || "IS"],
      ["Item 9 \xB7 Type / Wake Cat", items.item9 || ofp.aircraft_code],
      ["Item 10 \xB7 COM/NAV/SURV (RVSM/PBN)", items.item10 || "-"],
      ["Item 13 \xB7 Departure & EOBT", items.item13 || ofp.dep_icao],
      ["Item 15 \xB7 Speed / Level / Route", items.item15 || ofp.airway_spec || "DCT"],
      ["Item 16 \xB7 Dest / EET / Alternates", items.item16 || ofp.dest_icao],
      ["Item 18 \xB7 Other Info (PBN/DOF/EET)", items.item18 || "-"],
      ["Item 19 \xB7 Endurance / POB / SAR", items.item19 || "-"]
    ].map(
      ([k, v]) => `<tr><td style="width:240px;color:var(--ink-2)"><strong>${esc(k)}</strong></td><td>${esc(v)}</td></tr>`
    ).join("");
    dom.ofpModalBody.innerHTML = `
    <div class="table-scroll">
      <div class="insp-card-head">ICAO Doc 4444 Flight Plan Fields (Items 3\u201319 \xB7 Dynamic RVSM/PBN/Metric Level Mapping)</div>
      <table class="prov-table">
        <tbody>${itemRows}</tbody>
      </table>
    </div>
    <div class="fpl-grid">
      <div class="fpl-card">
        <div class="fpl-card-head">
          <strong>ICAO FPL (Doc 4444)</strong>
          <button type="button" class="btn btn-secondary btn-copy-block" data-copy="fpl">\u590D\u5236 FPL</button>
        </div>
        <pre class="ofp-raw-pre fpl-pre">${esc(ofp.icao_fpl || "N/A")}</pre>
      </div>
      <div class="fpl-card">
        <div class="fpl-card-head">
          <strong>AFTN Filing Message</strong>
          <button type="button" class="btn btn-secondary btn-copy-block" data-copy="aftn">\u590D\u5236 AFTN</button>
        </div>
        <pre class="ofp-raw-pre fpl-pre">${esc(ofp.aftn_message || "N/A")}</pre>
      </div>
      <div class="fpl-card">
        <div class="fpl-card-head">
          <strong>ACARS Cockpit Dispatch Uplink</strong>
          <button type="button" class="btn btn-secondary btn-copy-block" data-copy="acars">\u590D\u5236 ACARS</button>
        </div>
        <pre class="ofp-raw-pre fpl-pre">${esc(ofp.acars_uplink || "N/A")}</pre>
      </div>
    </div>
    <div class="fpl-card" style="margin-top:10px">
      <div class="fpl-card-head">
        <strong>ARINC 633-3 FlightPlan &amp; WeightAndBalance XML (Bidirectional OCC Schema)</strong>
        <button type="button" class="btn btn-secondary btn-copy-block" data-copy="arinc633">\u590D\u5236 ARINC 633 XML</button>
      </div>
      <pre class="ofp-raw-pre fpl-pre" style="max-height:220px">${esc(ofp.arinc633_xml || "N/A")}</pre>
    </div>
  `;
    dom.ofpModalBody.querySelectorAll(".btn-copy-block").forEach((btn) => {
      btn.addEventListener("click", () => {
        const k = btn.dataset.copy;
        const txt = k === "fpl" ? ofp.icao_fpl : k === "aftn" ? ofp.aftn_message : k === "arinc633" ? ofp.arinc633_xml : ofp.acars_uplink;
        if (txt) {
          navigator.clipboard?.writeText(txt).then(() => toast(`\u5DF2\u590D\u5236 ${k?.toUpperCase()} \u62A5\u6587`, "success"));
        }
      });
    });
  }
  function renderProvenanceView(ofp) {
    const dom = getDom();
    const ledger = ofp.provenance_ledger || state.provenanceLedger || [];
    const refUtc = ofp.reference_utc || state.referenceUtc || "-";
    const auditHash = ofp.audit_hash || state.telemetry?.audit_hash || "-";
    const kernelSha = ofp.code_manifest?.kernel_sha256 || state.health?.kernel_sha256 || "-";
    const liveAllowed = state.health?.allow_live_fetch !== false;
    const rows = ledger.map((item) => {
      const ok = ["OK", "VALID"].includes(item.status);
      const verFull = item.dataset_version || "-";
      const verShort = verFull.length > 20 ? `${verFull.slice(0, 12)}\u2026${verFull.slice(-6)}` : verFull;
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
        <span>KERNEL SHA: <strong>#${esc(String(kernelSha).slice(0, 10))}</strong></span>
        <span>MANIFEST: <strong>#${esc((ofp.manifest_hash || "-").slice(0, 8))}</strong></span>
      </div>
      <div style="display:flex;gap:6px">
        <button id="btn-sync-airports" type="button" class="btn btn-secondary" ${liveAllowed ? "" : "disabled"}>\u540C\u6B65\u673A\u573A\u5E93</button>
        <button id="btn-sync-navaids" type="button" class="btn btn-secondary" ${liveAllowed ? "" : "disabled"}>\u540C\u6B65\u5BFC\u822A\u53F0</button>
      </div>
    </div>
    <div class="table-scroll">
      <div class="insp-card-head">Full-Chain External, Dataset &amp; Code-Hash Provenance Ledger</div>
      <table class="prov-table">
        <thead>
          <tr>
            <th>NODE</th><th>PROVIDER</th><th>MODE</th><th>STATUS</th>
            <th>OBSERVED</th><th>FETCHED</th><th>VERSION</th><th>SHA256</th><th>DETAIL</th>
          </tr>
        </thead>
        <tbody>${rows || `<tr><td colspan="9" style="color:var(--ink-3)">\u6682\u65E0\u5BA1\u8BA1\u8BB0\u5F55</td></tr>`}</tbody>
      </table>
    </div>
    <div id="resilience-box" class="table-scroll">
      <div class="insp-card-head">External Provider Resilience (Singleflight \xB7 Circuit Breaker \xB7 Token Bucket)</div>
      <div style="font-size:11px;color:var(--ink-3);padding:4px 0">\u52A0\u8F7D\u7194\u65AD\u4E0E\u9650\u6D41\u9065\u6D4B\u4E2D...</div>
    </div>
    <div class="prov-attrib">
      Data Attribution: METAR/TAF &amp; SIGMETs from NOAA/NWS Aviation Weather Center (Public Domain); WAFS GRIB2 (0.25\xB0 statutory adapter) &amp; PCHIP 9-Level 4D GFS advisory fallback via Open-Meteo.com; Aerodrome/navaid geometry from OurAirports &amp; ARINC 424-20 CIFP. Performance uses BADA 4.x TEM or attached OEM SCAP packages; engineering reference unless paired with certified operator OEM SCAP &amp; statutory WAFS/AIS feeds.
    </div>
  `;
    fetchResilienceStatus().then((resp) => {
      const box = document.getElementById("resilience-box");
      if (!box) return;
      const rawMap = resp.providers || {};
      const coord = rawMap["_coordination"];
      const providers = Object.entries(rawMap).filter(([k]) => !k.startsWith("_")).map(([, v]) => v);
      box.innerHTML = `
        <div class="insp-card-head">External Provider Resilience (Coordinator: ${esc(coord?.backend || "local_memory")})</div>
        <table class="prov-table">
          <thead>
            <tr><th>PROVIDER</th><th>CIRCUIT</th><th>CALLS</th><th>FAILURES</th><th>COALESCED</th><th>REJECTED</th><th>TOKENS</th></tr>
          </thead>
          <tbody>
            ${providers.map((p) => {
        const st = p.breaker?.state || "CLOSED";
        const cls = st === "CLOSED" ? "ok" : st === "HALF_OPEN" ? "" : "danger";
        return `<tr>
                  <td><strong>${esc(p.provider)}</strong></td>
                  <td><span class="tag-chip ${cls}">${esc(st)}</span></td>
                  <td>${p.breaker?.total_calls ?? 0}</td>
                  <td>${p.breaker?.total_failures ?? 0}</td>
                  <td>${p.singleflight?.coalesced ?? 0}</td>
                  <td>${p.rate_limiter?.rejected_count ?? 0}</td>
                  <td>${p.rate_limiter?.available_tokens ?? 0} / ${p.rate_limiter?.capacity ?? 0}</td>
                </tr>`;
      }).join("")}
          </tbody>
        </table>
      `;
    }).catch(() => {
      const box = document.getElementById("resilience-box");
      if (box) box.innerHTML = "";
    });
    const syncAptBtn = document.getElementById("btn-sync-airports");
    if (syncAptBtn && liveAllowed) {
      syncAptBtn.addEventListener("click", async () => {
        syncAptBtn.disabled = true;
        syncAptBtn.textContent = "\u540C\u6B65\u4E2D...";
        try {
          const r = await syncAirportsApi();
          toast(`OurAirports \u673A\u573A\u5E93\u5DF2\u539F\u5B50\u5199\u5165 SQLite (${r.meta?.airport_count || 0} \u673A\u573A)`, "success", 3600);
          await _cb.onReloadAndRecompute();
          const updated = findOfpResult(state.activeOfpNodeId);
          if (updated?.ui) renderOfpModalContent(updated.ui);
        } catch (err) {
          toast(err instanceof Error ? err.message : String(err), "error", 4500);
          syncAptBtn.disabled = false;
          syncAptBtn.textContent = "\u540C\u6B65\u673A\u573A\u5E93";
        }
      });
    }
    const syncNavBtn = document.getElementById("btn-sync-navaids");
    if (syncNavBtn && liveAllowed) {
      syncNavBtn.addEventListener("click", async () => {
        syncNavBtn.disabled = true;
        syncNavBtn.textContent = "\u540C\u6B65\u4E2D...";
        try {
          const r = await syncNavaidsApi();
          toast(`OurAirports \u5BFC\u822A\u53F0\u5DF2\u5199\u5165 SQLite (${r.meta?.navaid_count || 0} \u5EA7 VOR/DME)`, "success", 3600);
          await _cb.onReloadAndRecompute();
          const updated = findOfpResult(state.activeOfpNodeId);
          if (updated?.ui) renderOfpModalContent(updated.ui);
        } catch (err) {
          toast(err instanceof Error ? err.message : String(err), "error", 4500);
          syncNavBtn.disabled = false;
          syncNavBtn.textContent = "\u540C\u6B65\u5BFC\u822A\u53F0";
        }
      });
    }
  }

  // src/releases_modal.ts
  var OVERRIDABLE_CHECKS = /* @__PURE__ */ new Set(["SIG-AIR", "NTM-ILS", "NTM-AMB", "WND-LIM"]);
  var _cb2 = {
    onReplayWorkflow: async () => {
    }
  };
  var _cachedReleases = [];
  function initReleasesModalCallbacks(cb) {
    _cb2 = cb;
  }
  async function openReleasesModal(selectReleaseId = null) {
    if (selectReleaseId) {
      state.selectedReleaseId = selectReleaseId;
      state.releasesViewTab = "releases";
    }
    getDom().releasesBackdrop.hidden = false;
    syncReleaseTabButtons();
    await refreshReleasesModal();
  }
  function syncReleaseTabButtons() {
    document.querySelectorAll(".rel-tab").forEach((b) => {
      b.classList.toggle("is-active", b.dataset.relTab === state.releasesViewTab);
    });
  }
  async function refreshReleasesModal() {
    const body = getDom().releasesModalBody;
    body.innerHTML = `<div class="insp-card" style="color:var(--ink-3)">\u6B63\u5728\u4ECE\u6301\u4E45\u5316\u5B58\u50A8\u52A0\u8F7D\u5F52\u6863\u4E0E PKI \u8BC1\u4E66\u72B6\u6001...</div>`;
    try {
      if (state.releasesViewTab === "audit") {
        const resp2 = await listAuditEventsApi(100);
        renderAuditLogView(resp2.events || []);
        return;
      }
      const resp = await listReleasesApi(50);
      _cachedReleases = resp.releases || [];
      if (!_cachedReleases.length) {
        state.selectedReleaseId = null;
        body.innerHTML = `
        <div class="insp-card" style="padding:20px;text-align:center;color:var(--ink-2)">
          <div style="font-weight:600;margin-bottom:6px">\u5C1A\u65E0\u5DF2\u5F52\u6863\u7684 OFP \u653E\u884C\u7248\u672C</div>
          <div style="font-size:11.5px;color:var(--ink-3)">\u8BF7\u5728\u8FD0\u884C\u5DE5\u4F5C\u6D41\u540E\u6253\u5F00\u300COFP / \u822A\u56FE\u300D\u5E76\u70B9\u51FB\u300C\u5F52\u6863\u653E\u884C\u5355\u300D\uFF0C\u5373\u53EF\u5728\u6B64\u6267\u884C X.509/RFC 3161 \u975E\u5BF9\u79F0\u53CC\u7B7E\u3001DCS LMC \u4FEE\u8BA2\u4E0E ACARS OOOI / Flight Following \u76D1\u63A7\u3002</div>
        </div>
      `;
        return;
      }
      if (!state.selectedReleaseId || !_cachedReleases.some((r) => r.release_id === state.selectedReleaseId)) {
        state.selectedReleaseId = _cachedReleases[0].release_id;
      }
      const fullResp = await getReleaseApi(state.selectedReleaseId);
      renderReleasesSplitView(_cachedReleases, fullResp.release);
    } catch (err) {
      body.innerHTML = `<div class="insp-card" style="color:var(--fail)">\u52A0\u8F7D\u5931\u8D25: ${esc(err instanceof Error ? err.message : String(err))}</div>`;
    }
  }
  function signoffChip(status, expired) {
    if (expired) return `<span class="tag-chip danger">EXPIRED (121.687)</span>`;
    if (status === "JOINT_RELEASED") return `<span class="tag-chip ok">JOINT RELEASED</span>`;
    if (status === "DISPATCHER_SIGNED") return `<span class="tag-chip live">DISP SIGNED</span>`;
    return `<span class="tag-chip muted">DRAFT</span>`;
  }
  function renderReleasesSplitView(list, selected) {
    const body = getDom().releasesModalBody;
    const role = state.principal?.role || "ADMIN";
    const listItems = list.map((r) => {
      const active = r.release_id === selected.release_id ? "is-active" : "";
      const amendTag = r.amendment_seq ? ` <span class="tag-chip" style="font-size:9px">AMD#${r.amendment_seq}</span>` : "";
      return `
        <button type="button" class="rel-list-item ${active}" data-rid="${esc(r.release_id)}">
          <div class="rel-item-top">
            <span class="rel-item-flt">${esc(r.flight_no)} <span class="mono-chip">v${r.version}</span>${amendTag}</span>
            <span class="verdict-chip ${esc(r.decision)}" style="font-size:9.5px;padding:1px 5px">${esc(r.decision)}</span>
          </div>
          <div class="rel-item-mid">
            <span>${esc(r.dep_icao)} \u2192 ${esc(r.dest_icao)}</span>
            ${signoffChip(r.status, r.is_expired)}
          </div>
          <div class="rel-item-bot">
            <span>#${esc(r.audit_hash.slice(0, 8))} \xB7 ${esc(r.lifecycle_state || "PLANNED")}</span>
            <span>${esc(shortUtc(r.created_at_utc))}</span>
          </div>
        </button>
      `;
    }).join("");
    const dispSign = selected.signoffs.find((s) => s.role === "DISPATCHER") || null;
    const captSign = selected.signoffs.find((s) => s.role === "CAPTAIN") || null;
    const isNoGo = selected.decision === "NO-GO";
    const isExpired = Boolean(selected.is_expired);
    const canDispSign = !isNoGo && !isExpired && !dispSign && (role === "ADMIN" || role === "CHIEF_DISPATCHER" || role === "DISPATCHER");
    const canCaptSign = !isNoGo && !isExpired && Boolean(dispSign) && !captSign && (role === "ADMIN" || role === "CAPTAIN");
    const canChiefOverride = role === "ADMIN" || role === "CHIEF_DISPATCHER";
    const renderSignedCard = (title, rec) => {
      const pkiOk = rec.pki_verified === true;
      const ocsp = rec.pki_verification?.ocsp_status || "GOOD";
      const pkiBadge = pkiOk ? `<span class="tag-chip ok pki-badge">X.509 + RFC 3161 VERIFIED</span>` : `<span class="tag-chip danger pki-badge">${ocsp === "REVOKED" ? "CERT REVOKED (CRL/OCSP)" : "PKI UNVERIFIED"}</span>`;
      return `
      <div class="signoff-card is-signed">
        <div class="signoff-card-head">
          <strong>${esc(title)}</strong>
          ${pkiBadge}
        </div>
        <div class="strip-row"><span>SIGNER</span><span>${esc(rec.signer_name)} (${esc(rec.license_no)})</span></div>
        <div class="strip-row"><span>SIGNED UTC</span><span>${esc(rec.signed_at_utc)}</span></div>
        <div class="strip-row"><span>X.509 SERIAL / OCSP</span><span class="mono-chip">${esc((rec.cert_serial_hex || rec.key_fingerprint || "-").slice(0, 12))} \xB7 ${esc(ocsp)}</span></div>
        <div class="strip-row"><span>RFC 3161 TSA</span><span title="${esc(rec.tsa_token_sha256 || "")}">${esc(rec.tsa_mode || "TSA")}:${esc((rec.tsa_token_sha256 || rec.signature_sha256).slice(0, 12))}\u2026</span></div>
        ${rec.remarks ? `<div class="strip-row"><span>REMARKS</span><span>${esc(rec.remarks)}</span></div>` : ""}
      </div>
    `;
    };
    const authLocked = Boolean(state.principal?.auth_required);
    const lockAttr = authLocked ? 'readonly title="\u670D\u52A1\u7AEF\u5DF2\u542F\u7528\u8EAB\u4EFD\u5F3A\u7ED1\u5B9A\uFF1A\u7B7E\u5B57\u59D3\u540D\u4E0E\u6267\u7167\u53F7\u7531\u767B\u5F55\u6001\u4EE4\u724C\u5F3A\u5236\u88C1\u51B3"' : "";
    const captDefaultName = authLocked || role === "CAPTAIN" ? state.principal?.name || "CAPT. ON DUTY" : "CAPT. A. CHEN";
    const captDefaultLic = authLocked || role === "CAPTAIN" ? state.principal?.license_no || "CAAC-ATPL-30119" : "CAAC-ATPL-30119";
    const dispPanel = dispSign ? renderSignedCard("1. \u98DE\u884C\u7B7E\u6D3E\u5458\u7B7E\u5B57 (DISPATCHER)", dispSign) : `
      <div class="signoff-card">
        <div class="signoff-card-head">
          <strong>1. \u98DE\u884C\u7B7E\u6D3E\u5458\u7B7E\u5B57 (DISPATCHER)</strong>
          <span class="tag-chip ${isNoGo || isExpired ? "danger" : "muted"}">${isExpired ? "EXPIRED" : isNoGo ? "NO-GO BLOCKED" : "PENDING"}</span>
        </div>
        ${isExpired ? `<div style="font-size:11px;color:var(--fail)">\u5EF6\u8BEF\u8D85\u671F\u81EA\u52A8\u4F5C\u5E9F\uFF08\u6709\u6548\u671F\u622A\u6B62 ${esc(selected.valid_until_utc)}\uFF09\uFF0C\u8BF7\u91CD\u65B0\u6267\u884C\u5E76\u5F52\u6863\u65B0\u7248\u672C\u3002</div>` : isNoGo ? `<div style="font-size:11px;color:var(--fail)">CCAR-121 \u5F3A\u963B\u65AD\uFF1ANO-GO \u653E\u884C\u5355\u4E0D\u53EF\u6267\u884C\u7B7E\u6D3E\u7B7E\u5B57\u3002</div>` : canDispSign ? `
              <div class="signoff-form" data-role="DISPATCHER">
                <div class="signoff-inputs">
                  <input class="field-input" id="disp-name" placeholder="\u7B7E\u6D3E\u5458\u59D3\u540D" value="${esc(state.principal?.name || "DISPATCHER ON DUTY")}" ${lockAttr} />
                  <input class="field-input" id="disp-lic" placeholder="\u7B7E\u6D3E\u5458\u6267\u7167\u53F7" value="${esc(state.principal?.license_no || "CAAC-FD-88201")}" ${lockAttr} />
                </div>
                <input class="field-input" id="disp-rem" placeholder="\u653E\u884C\u6279\u6CE8\uFF08\u53EF\u9009\uFF09" value="CCAR-121 DISPATCH RELEASE VERIFIED" />
                <button type="button" class="btn btn-primary" id="btn-sign-disp">X.509 + RFC 3161 \u7B7E\u6D3E\u5458\u7B7E\u5B57</button>
              </div>
            ` : `<div style="font-size:11px;color:var(--ink-3)">\u5F53\u524D RBAC \u89D2\u8272 (${esc(role)}) \u65E0\u6743\u6267\u884C\u7B7E\u6D3E\u5458\u7B7E\u5B57\u3002</div>`}
      </div>
    `;
    const captPanel = captSign ? renderSignedCard("2. \u8D23\u4EFB\u673A\u957F\u5171\u540C\u7B7E\u5B57 (CAPTAIN / PIC)", captSign) : `
      <div class="signoff-card">
        <div class="signoff-card-head">
          <strong>2. \u8D23\u4EFB\u673A\u957F\u5171\u540C\u7B7E\u5B57 (CAPTAIN / PIC)</strong>
          <span class="tag-chip ${isNoGo || isExpired ? "danger" : dispSign ? "live" : "muted"}">${isExpired ? "EXPIRED" : isNoGo ? "NO-GO BLOCKED" : dispSign ? "AWAITING PIC" : "WAITING DISP"}</span>
        </div>
        ${isExpired ? `<div style="font-size:11px;color:var(--fail)">\u653E\u884C\u5355\u5DF2\u8D85\u671F\u4F5C\u5E9F\u3002</div>` : isNoGo ? `<div style="font-size:11px;color:var(--fail)">NO-GO \u653E\u884C\u5355\u7981\u6B62\u673A\u957F\u8054\u5408\u7B7E\u5B57\u3002</div>` : !dispSign ? `<div style="font-size:11px;color:var(--ink-3)">CCAR-121.663 \u987A\u5E8F\u9501\uFF1A\u987B\u5148\u5B8C\u6210\u98DE\u884C\u7B7E\u6D3E\u5458 X.509 \u7B7E\u5B57\uFF0C\u65B9\u53EF\u5F00\u653E\u673A\u957F\u8054\u5408\u7B7E\u5B57\u3002</div>` : canCaptSign ? `
              <div class="signoff-form" data-role="CAPTAIN">
                <div class="signoff-inputs">
                  <input class="field-input" id="capt-name" placeholder="\u8D23\u4EFB\u673A\u957F\u59D3\u540D" value="${esc(captDefaultName)}" ${lockAttr} />
                  <input class="field-input" id="capt-lic" placeholder="\u822A\u7EBF\u8FD0\u8F93\u6267\u7167\u53F7 (ATPL)" value="${esc(captDefaultLic)}" ${lockAttr} />
                </div>
                <input class="field-input" id="capt-rem" placeholder="\u673A\u957F\u63A5\u53D7\u653E\u884C\u6279\u6CE8\uFF08\u53EF\u9009\uFF09" value="PIC CONCURS WITH JOINT DISPATCH RELEASE" />
                <button type="button" class="btn btn-primary" id="btn-sign-capt">X.509 + RFC 3161 \u673A\u957F\u8054\u5408\u7B7E\u5B57</button>
              </div>
            ` : `<div style="font-size:11px;color:var(--ink-3)">\u5F53\u524D RBAC \u89D2\u8272 (${esc(role)}) \u65E0\u6743\u6267\u884C\u673A\u957F\u7B7E\u5B57\uFF08\u804C\u8D23\u5206\u79BB\uFF09\u3002</div>`}
      </div>
    `;
    const ofp = selected.ofp_release;
    const overridableFails = (ofp.checks || []).filter(
      (c) => c.status === "FAIL" && OVERRIDABLE_CHECKS.has(c.code)
    );
    const existingOverrides = selected.overrides || [];
    const overrideSection = overridableFails.length > 0 && canChiefOverride || existingOverrides.length > 0 ? `
        <div class="override-box">
          <div class="insp-card-head" style="margin-bottom:6px">Chief Dispatcher Audited Override (Feed / Advisory / Ambiguous NOTAM \u2014 X.509 + RFC 3161)</div>
          ${existingOverrides.map(
      (o) => `
              <div class="strip-row">
                <span><span class="tag-chip">${esc(o.check_code)}</span> ${esc(o.approver_name)} (${esc(o.license_no)})</span>
                <span>${esc(o.justification)}</span>
              </div>`
    ).join("")}
          ${overridableFails.length > 0 && canChiefOverride ? `
                <div class="override-form">
                  <select id="ovr-check" class="field-input" style="max-width:150px">
                    ${overridableFails.map((c) => `<option value="${esc(c.code)}">${esc(c.code)}</option>`).join("")}
                  </select>
                  <input id="ovr-reason" class="field-input" placeholder="\u8F93\u5165\u4EBA\u5DE5\u6838\u5BF9\u539F\u59CB\u62A5\u6587\u540E\u7684\u8BE6\u7EC6\u8C41\u514D\u7406\u7531\uFF08\u81F3\u5C1110\u5B57\uFF09..." />
                  <button type="button" class="btn btn-secondary" id="btn-submit-override">\u4E3B\u4EFB\u7B7E\u6D3E\u8C41\u514D</button>
                </div>` : ""}
        </div>
      ` : "";
    const navFixes = (ofp.navlog || []).filter((lg) => lg.phase !== "DEP").map((lg) => lg.fix);
    const defaultFix = navFixes[Math.floor(navFixes.length / 2)] || ofp.dest_icao;
    const midLeg = (ofp.navlog || []).find((lg) => lg.fix === defaultFix);
    const defaultEfob = midLeg ? midLeg.efob_kg : Math.round(ofp.block_fuel_kg * 0.5);
    const ffReports = selected.flight_following || [];
    const ffRows = ffReports.map((r) => {
      const cls = r.status_flag === "NOMINAL" ? "ok" : r.status_flag === "BURN_EXCEEDING_PLAN" ? "" : "danger";
      return `
        <tr>
          <td>${esc(shortUtc(r.reported_at_utc))}</td>
          <td><strong>${esc(r.fix_ident)}</strong></td>
          <td>FL${r.actual_fl}</td>
          <td>${r.actual_efob_kg} / ${r.planned_efob_kg} kg</td>
          <td style="color:${r.fuel_delta_kg >= 0 ? "var(--go)" : "var(--warn)"}"><strong>${r.fuel_delta_kg >= 0 ? "+" : ""}${r.fuel_delta_kg} kg</strong></td>
          <td><span class="tag-chip ${cls}">${esc(r.redispatch_decision)}</span></td>
        </tr>`;
    }).join("");
    const ffPanel = `
    <div class="ff-panel">
      <div class="insp-card-head" style="margin-bottom:6px">OCC Closed-Loop Bus \xB7 DCS LMC \xB7 ACARS OOOI \xB7 In-Flight Flight Following</div>
      <div class="ff-form" style="margin-bottom:8px">
        <span class="tag-chip live">STATE: ${esc(selected.lifecycle_state || "PLANNED")}</span>
        <button type="button" class="btn btn-secondary btn-oooi" data-oooi="OUT">ACARS OUT</button>
        <button type="button" class="btn btn-secondary btn-oooi" data-oooi="OFF">ACARS OFF</button>
        <button type="button" class="btn btn-secondary btn-oooi" data-oooi="ON">ACARS ON</button>
        <button type="button" class="btn btn-secondary btn-oooi" data-oooi="IN">ACARS IN</button>
        <input id="lmc-cargo" class="field-input" type="number" style="max-width:115px" value="650" placeholder="LMC kg" />
        <button type="button" class="btn btn-secondary" id="btn-apply-lmc">DCS LMC \u4FEE\u8BA2</button>
      </div>
      <div class="ff-form">
        <select id="ff-fix" class="field-input" style="max-width:120px">
          ${(navFixes.length ? navFixes : [ofp.dest_icao]).map((f) => `<option value="${esc(f)}" ${f === defaultFix ? "selected" : ""}>${esc(f)}</option>`).join("")}
        </select>
        <input id="ff-fl" class="field-input" type="number" style="max-width:95px" value="${ofp.effective_fl}" placeholder="FL" />
        <input id="ff-efob" class="field-input" type="number" style="max-width:120px" value="${defaultEfob}" placeholder="\u5B9E\u9645 EFOB kg" />
        <input id="ff-notes" class="field-input" placeholder="\u7A7A\u4E2D\u4F4D\u7F6E\u62A5\u544A / \u5907\u964D\u4FEE\u6B63\u5907\u6CE8 (\u53EF\u9009)" value="ACARS POS REPORT" />
        <button type="button" class="btn btn-secondary" id="btn-submit-ff">\u4E0A\u62A5\u4F4D\u7F6E/\u6CB9\u91CF</button>
      </div>
      ${ffRows ? `<div class="table-scroll" style="margin-top:8px">
              <table class="prov-table">
                <thead><tr><th>UTC</th><th>FIX</th><th>ACT FL</th><th>ACT / PLAN EFOB</th><th>DELTA</th><th>DECISION</th></tr></thead>
                <tbody>${ffRows}</tbody>
              </table>
            </div>` : `<div style="font-size:11px;color:var(--ink-3);margin-top:6px">\u6682\u65E0\u7A7A\u4E2D\u4F4D\u7F6E\u62A5\u544A\u3002\u652F\u6301\u4E0A\u62A5 ACARS OOOI\u3001DCS \u6700\u540E\u5206\u949F\u4E1A\u8F7D\u4FEE\u6B63\uFF08\u89E6\u53D1 Amended Release\uFF09\u53CA\u7A7A\u4E2D EFOB \u76D1\u63A7\u3002</div>`}
    </div>
  `;
    body.innerHTML = `
    <div class="rel-split">
      <div class="rel-list-col">${listItems}</div>
      <div class="rel-detail-col">
        <div class="rel-detail-head">
          <div>
            <div style="display:flex;align-items:center;gap:8px;flex-wrap:wrap">
              <strong style="font-size:14px">${esc(selected.flight_no)} \xB7 Version ${selected.version}${selected.amendment_seq ? ` (AMD #${selected.amendment_seq})` : ""}</strong>
              <span class="verdict-chip ${esc(selected.decision)}">${esc(selected.decision)}</span>
              ${signoffChip(selected.status, selected.is_expired)}
              ${selected.pki_all_verified === true ? `<span class="tag-chip ok pki-badge">X.509 + RFC 3161 VERIFIED</span>` : ""}
            </div>
            <div style="font-family:var(--mono);font-size:10.5px;color:var(--ink-3);margin-top:3px">
              ID: ${esc(selected.release_id)} \xB7 AUDIT #${esc(selected.audit_hash)} \xB7 VALID UNTIL ${esc(shortUtc(selected.valid_until_utc))}
            </div>
          </div>
          <button type="button" class="btn btn-secondary" id="btn-replay-release">\u52A0\u8F7D\u5230\u753B\u5E03\u590D\u73B0</button>
        </div>

        <div class="summary-strip" style="grid-template-columns:repeat(4,1fr)">
          <div class="summary-box"><div class="kpi-k">ROUTE</div><div class="kpi-v">${esc(selected.dep_icao)} \u2192 ${esc(selected.dest_icao)}</div></div>
          <div class="summary-box"><div class="kpi-k">AIRCRAFT</div><div class="kpi-v">${esc(ofp.aircraft_code)}</div></div>
          <div class="summary-box"><div class="kpi-k">BLOCK / TRIP</div><div class="kpi-v">${ofp.block_fuel_kg} / ${ofp.trip_fuel_kg} kg</div></div>
          <div class="summary-box"><div class="kpi-k">CRUISE / EET</div><div class="kpi-v">${esc(ofp.flight_level_label || `FL${ofp.effective_fl}`)} \xB7 ${ofp.eet_min}m</div></div>
        </div>

        ${overrideSection}

        <div class="insp-card-head" style="margin-top:2px">CCAR-121.663 Non-Repudiable X.509 CA + CRL/OCSP + RFC 3161 Dual Sign-Off Ledger</div>
        <div class="signoff-grid">
          ${dispPanel}
          ${captPanel}
        </div>

        ${(selected.lmc_amendments || []).length > 0 ? `
            <div class="override-box" style="margin-top:10px">
              <div class="insp-card-head" style="margin-bottom:6px">Immutable Post-Signoff DCS LMC Ledger (Original Signed OFP Unmodified)</div>
              ${(selected.lmc_amendments || []).map(
      (m) => `
                  <div class="strip-row">
                    <span>
                      <span class="mono-chip">${esc(m.lmc_id)}</span>
                      \u0394PAX ${m.pax_delta >= 0 ? "+" : ""}${m.pax_delta} \xB7 \u0394CARGO ${m.cargo_delta_kg >= 0 ? "+" : ""}${m.cargo_delta_kg}kg \xB7 \u0394ZFW ${m.zfw_delta_kg >= 0 ? "+" : ""}${m.zfw_delta_kg}kg (TOW ${Math.round(m.new_tow_kg)}kg)
                    </span>
                    <span>
                      ${m.pic_reack_required ? `<span class="tag-chip danger">PIC RE-ACK REQUIRED</span>` : `<span class="tag-chip ok">IN-ENVELOPE</span>`}
                      <span style="font-size:10px;color:var(--ink-3);margin-left:6px">${esc(shortUtc(m.created_at_utc))}</span>
                    </span>
                  </div>`
    ).join("")}
            </div>` : ""}

        ${ffPanel}
      </div>
    </div>
  `;
    body.querySelectorAll(".rel-list-item").forEach((btn) => {
      btn.addEventListener("click", async () => {
        const rid = btn.dataset.rid;
        if (!rid || rid === state.selectedReleaseId) return;
        state.selectedReleaseId = rid;
        await refreshReleasesModal();
      });
    });
    document.getElementById("btn-replay-release")?.addEventListener("click", async () => {
      getDom().releasesBackdrop.hidden = true;
      await _cb2.onReplayWorkflow(selected.workflow);
      toast(`\u5DF2\u590D\u73B0\u5F52\u6863\u7248\u672C ${selected.flight_no} v${selected.version}`, "success");
    });
    document.getElementById("btn-submit-override")?.addEventListener("click", async () => {
      const code = document.getElementById("ovr-check")?.value;
      const reason = document.getElementById("ovr-reason")?.value.trim();
      try {
        await overrideReleaseCheckApi(selected.release_id, {
          check_code: code,
          justification: reason
        });
        toast(`\u5DF2\u5BF9 ${code} \u7B7E\u53D1 X.509 + RFC 3161 \u4E3B\u4EFB\u7B7E\u6D3E\u7559\u75D5\u8C41\u514D`, "success");
        await refreshReleasesModal();
      } catch (err) {
        toast(err instanceof Error ? err.message : String(err), "error", 4500);
      }
    });
    document.getElementById("btn-sign-disp")?.addEventListener("click", async () => {
      const name = document.getElementById("disp-name")?.value.trim();
      const lic = document.getElementById("disp-lic")?.value.trim();
      const rem = document.getElementById("disp-rem")?.value.trim();
      try {
        await signoffReleaseApi(selected.release_id, {
          role: "DISPATCHER",
          expected_audit_hash: selected.audit_hash,
          signer_name: name,
          license_no: lic,
          remarks: rem
        });
        toast("\u7B7E\u6D3E\u5458 X.509 + RFC 3161 \u975E\u5BF9\u79F0\u7B7E\u5B57\u5DF2\u5199\u5165\u52A0\u5BC6\u8D26\u672C", "success");
        await refreshReleasesModal();
      } catch (err) {
        toast(err instanceof Error ? err.message : String(err), "error", 4500);
      }
    });
    document.getElementById("btn-sign-capt")?.addEventListener("click", async () => {
      const name = document.getElementById("capt-name")?.value.trim();
      const lic = document.getElementById("capt-lic")?.value.trim();
      const rem = document.getElementById("capt-rem")?.value.trim();
      try {
        await signoffReleaseApi(selected.release_id, {
          role: "CAPTAIN",
          expected_audit_hash: selected.audit_hash,
          signer_name: name,
          license_no: lic,
          remarks: rem
        });
        toast("\u673A\u957F X.509 + RFC 3161 \u8054\u5408\u7B7E\u5B57\u5B8C\u6210 \u2014 JOINT_RELEASED", "success", 3600);
        await refreshReleasesModal();
      } catch (err) {
        toast(err instanceof Error ? err.message : String(err), "error", 4500);
      }
    });
    body.querySelectorAll(".btn-oooi").forEach((btn) => {
      btn.addEventListener("click", async () => {
        const ev = btn.dataset.oooi;
        try {
          const r = await ingestAcarsOooiApi({ release_id: selected.release_id, event: ev });
          toast(`ACARS ${ev} \u5DF2\u63A5\u6536 -> \u822A\u73ED\u751F\u547D\u5468\u671F\u8DC3\u8FC1\u81F3 ${r.lifecycle_state}`, "success");
          await refreshReleasesModal();
        } catch (err) {
          toast(err instanceof Error ? err.message : String(err), "error", 4500);
        }
      });
    });
    document.getElementById("btn-apply-lmc")?.addEventListener("click", async () => {
      const cargoDelta = Number(document.getElementById("lmc-cargo")?.value || 0);
      try {
        const r = await applyDcsLmcApi({ release_id: selected.release_id, cargo_delta_kg: cargoDelta });
        if (r.amendment_triggered && r.amended_release_id) {
          state.selectedReleaseId = r.amended_release_id;
          toast(`DCS LMC \u0394${r.delta_mass_kg}kg \u8D85\u51FA\u9608\u503C\uFF0C\u5DF2\u81EA\u52A8\u751F\u6210\u4FEE\u8BA2\u653E\u884C\u5355 ${r.amended_release_id}`, "success", 4200);
        } else {
          toast(`DCS LMC \u0394${r.delta_mass_kg}kg \u5728\u5BB9\u5DEE\u5305\u7EBF\u5185\uFF0C\u5DF2\u8BB0\u5F55`, "success");
        }
        await refreshReleasesModal();
      } catch (err) {
        toast(err instanceof Error ? err.message : String(err), "error", 4500);
      }
    });
    document.getElementById("btn-submit-ff")?.addEventListener("click", async () => {
      const fix = document.getElementById("ff-fix")?.value;
      const fl = Number(document.getElementById("ff-fl")?.value || ofp.effective_fl);
      const efob = Number(document.getElementById("ff-efob")?.value || defaultEfob);
      const notes = document.getElementById("ff-notes")?.value.trim();
      try {
        await flightFollowingApi(selected.release_id, {
          fix_ident: fix,
          actual_fl: fl,
          actual_efob_kg: efob,
          notes
        });
        toast(`\u5DF2\u8BB0\u5F55\u7A7A\u4E2D\u4F4D\u7F6E\u62A5\u544A ${fix} (EFOB ${efob} kg)`, "success");
        await refreshReleasesModal();
      } catch (err) {
        toast(err instanceof Error ? err.message : String(err), "error", 4500);
      }
    });
  }
  function renderAuditLogView(events) {
    const rows = events.map(
      (ev) => `
      <tr>
        <td>${esc(shortUtc(ev.created_at_utc))}</td>
        <td><span class="tag-chip live">${esc(ev.event_type)}</span></td>
        <td>${esc(ev.actor_id)} <span class="mono-chip">${esc(ev.actor_role)}</span></td>
        <td>${esc(ev.resource_id)}</td>
        <td class="prov-detail-cell" style="max-width:340px">${esc(ev.summary)}</td>
      </tr>
    `
    ).join("");
    getDom().releasesModalBody.innerHTML = `
    <div class="table-scroll">
      <div class="insp-card-head">Persistent Tenant-Isolated Security, PKI &amp; Operational Audit Events</div>
      <table class="prov-table">
        <thead>
          <tr><th>TIMESTAMP</th><th>EVENT</th><th>ACTOR / ROLE</th><th>RESOURCE</th><th>SUMMARY</th></tr>
        </thead>
        <tbody>${rows || `<tr><td colspan="5" style="color:var(--ink-3)">\u6682\u65E0\u5BA1\u8BA1\u4E8B\u4EF6</td></tr>`}</tbody>
      </table>
    </div>
  `;
  }

  // src/main.ts
  async function bootstrapWorkspace() {
    try {
      state.principal = await fetchPrincipal();
      updateRbacBadge();
    } catch {
      state.principal = null;
    }
    await loadSchemas(false);
    await loadWorkflowList();
    if (state.workflows.length > 0) {
      await loadWorkflowById(state.workflows[0].id);
    }
  }
  function updateRbacBadge() {
    const dom = getDom();
    if (!state.principal) {
      dom.rbacBadge.textContent = "GUEST";
      return;
    }
    dom.rbacBadge.textContent = state.principal.role;
    dom.rbacBadge.title = `${state.principal.name} (${state.principal.user_id}) \xB7 ${state.principal.role} \xB7 License ${state.principal.license_no} \u2014 \u70B9\u51FB\u5207\u6362\u8EAB\u4EFD\u4EE4\u724C`;
  }
  async function init() {
    initCanvasCallbacks({
      onRenderInspector: () => renderInspector(scheduleAutoRun),
      onScheduleAutoRun: scheduleAutoRun,
      onOpenOfp: (nid) => openOfpModal(nid)
    });
    initOfpModalCallbacks({
      onReloadAndRecompute: async () => {
        await loadSchemas(true);
        await executeGraph(true, false);
      },
      onOpenReleasesWithId: (rid) => {
        void openReleasesModal(rid);
      }
    });
    initReleasesModalCallbacks({
      onReplayWorkflow: async (wf) => {
        setWorkflow(wf);
        await executeGraph(true, false);
        requestAnimationFrame(() => requestAnimationFrame(fitView));
      }
    });
    initOccDeskCallbacks({
      onLoadPreset: async (wfId) => {
        await loadWorkflowById(wfId);
      },
      onOpenReleaseSignoff: async (rid) => {
        await openReleasesModal(rid);
      }
    });
    bindEvents();
    try {
      const health = await fetchHealth();
      state.health = health;
      if (health?.version) {
        const parts = String(health.version).split(".");
        getDom().brandVer.textContent = `v${parts[0]}.${parts[1] || "0"}`;
      }
      if (health?.auth_required && !state.apiKey) {
        showAuthModal("", false);
        return;
      }
      await bootstrapWorkspace();
    } catch (err) {
      toast(`Init failed: ${err instanceof Error ? err.message : String(err)}`, "error", 5e3);
    }
  }
  async function loadSchemas(reload = false) {
    const data = await fetchSchemas(reload);
    state.socketTypes = data.socket_types || {};
    state.categories = data.categories || [];
    state.schemaList = data.nodes || [];
    state.schemas = {};
    for (const s of state.schemaList) state.schemas[s.node_type] = s;
    getDom().moduleCount.textContent = String(state.schemaList.length);
    renderModuleRail();
    renderSocketLegend();
  }
  async function loadWorkflowList() {
    const data = await fetchWorkflowList();
    state.workflows = data.workflows || [];
    const sel = getDom().workflowSelect;
    sel.innerHTML = "";
    for (const wf of state.workflows) {
      const o = document.createElement("option");
      o.value = wf.id;
      o.textContent = wf.name;
      sel.appendChild(o);
    }
  }
  async function loadWorkflowById(id) {
    const wf = await fetchWorkflowById(id);
    setWorkflow(wf);
    await executeGraph(false, false);
    requestAnimationFrame(() => requestAnimationFrame(fitView));
  }
  function setWorkflow(wf) {
    state.workflow = {
      name: wf.name || wf.workflow_name || "Dispatch Workflow",
      description: wf.description || "",
      nodes: JSON.parse(JSON.stringify(wf.nodes || [])),
      edges: JSON.parse(JSON.stringify(wf.edges || []))
    };
    if (wf.reference_utc) {
      state.workflow.reference_utc = wf.reference_utc;
    }
    state.results = {};
    state.telemetry = null;
    state.provenanceLedger = [];
    state.referenceUtc = null;
    state.selectedNodeId = state.workflow.nodes[0]?.id || null;
    const dom = getDom();
    dom.hudScenarioName.textContent = state.workflow.name;
    dom.hudReleaseDot.className = "hud-scenario-dot";
    renderNodes();
    requestAnimationFrame(() => {
      renderEdges();
      renderInspector(scheduleAutoRun);
    });
  }
  function renderModuleRail() {
    const dom = getDom();
    const q = dom.moduleSearch.value.trim().toLowerCase();
    const groups = /* @__PURE__ */ new Map();
    for (const s of state.schemaList) {
      const hay = `${s.title} ${s.subtitle} ${s.category} ${s.node_type} ${s.standard_ref}`.toLowerCase();
      if (q && !hay.includes(q)) continue;
      const arr = groups.get(s.category) || [];
      arr.push(s);
      groups.set(s.category, arr);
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
    const el = getDom().socketLegend;
    el.innerHTML = "";
    for (const meta of Object.values(state.socketTypes)) {
      const span = document.createElement("span");
      span.className = "legend-item";
      span.innerHTML = `<span class="legend-dot" style="background:${safeCssColor(meta.color)}"></span><span>${esc(meta.label_zh)}</span>`;
      el.appendChild(span);
    }
  }
  var _activeExecController = null;
  var _execSeq = 0;
  var _paletteMatches = [];
  var _paletteFocusIdx = 0;
  function abortActiveExecution() {
    if (_activeExecController) {
      _activeExecController.abort();
      _activeExecController = null;
    }
  }
  function scheduleAutoRun() {
    if (!getDom().chkAutoRun.checked) return;
    if (state.autoTimer !== null) window.clearTimeout(state.autoTimer);
    state.autoTimer = window.setTimeout(() => {
      void executeGraph(false, false);
    }, 320);
  }
  async function executeGraph(force = false, refreshExternal = false) {
    abortActiveExecution();
    const controller = new AbortController();
    _activeExecController = controller;
    const seq = ++_execSeq;
    const dom = getDom();
    dom.btnRun.classList.add("is-busy");
    dom.btnForceRun.classList.add("is-busy");
    dom.btnRefreshLive.classList.add("is-busy");
    dom.btnRun.disabled = true;
    dom.btnForceRun.disabled = true;
    dom.btnRefreshLive.disabled = true;
    try {
      const resp = await executeWorkflowStreamApi(
        state.workflow,
        force,
        refreshExternal,
        (ev) => {
          if (seq !== _execSeq) return;
          if (ev.event === "node_start" && ev.node_id) {
            setNodeLiveStatus(ev.node_id, "running", "RUN...");
            dom.telemetryPill.innerHTML = `<span class="tele-run">SSE ${ev.index || 0}/${ev.total || state.workflow.nodes.length}</span><span>\xB7</span><span>${esc(ev.title || ev.node_type || "")}</span>`;
          } else if (ev.event === "node_done" && ev.node_id) {
            setNodeLiveStatus(
              ev.node_id,
              ev.cache_hit ? "cached" : "executed",
              ev.cache_hit ? "CACHE" : `${ev.duration_ms ?? 0}ms`
            );
          } else if (ev.event === "node_error" && ev.node_id) {
            setNodeLiveStatus(ev.node_id, "error", "ERR");
          } else if (ev.event === "coupled_iteration") {
            dom.telemetryPill.innerHTML = `<span class="tele-run">COUPLED IT#${ev.iteration || 1}</span><span>\xB7</span><span>\u0394${ev.delta_tow_kg ?? 0}kg</span>`;
          }
        },
        controller.signal
      );
      if (seq !== _execSeq) return;
      state.results = resp.results || {};
      state.telemetry = resp.telemetry || null;
      state.provenanceLedger = resp.provenance_ledger || [];
      state.referenceUtc = resp.reference_utc || null;
      const gate = Object.values(state.results).find((r) => r.node_type === "ReleaseGate");
      const decision = String(gate?.ui?.decision || "");
      dom.hudReleaseDot.className = `hud-scenario-dot ${decision}`;
      renderNodes();
      requestAnimationFrame(() => {
        renderEdges();
        renderInspector(scheduleAutoRun);
      });
      if (state.telemetry) {
        const t = state.telemetry;
        dom.telemetryPill.innerHTML = `
        <span class="tele-run">RUN ${t.executed_count}</span>
        <span>/</span>
        <span class="tele-cache">CACHE ${t.cached_count}</span>
        <span>\xB7</span>
        <span>${t.total_ms}ms</span>
        <span>\xB7</span>
        <span>#${esc(t.audit_hash.slice(0, 6))}</span>
      `;
        if (refreshExternal) {
          toast(`\u5916\u90E8\u5B9E\u51B5\u5DF2\u5237\u65B0\u5E76\u6D41\u5F0F\u91CD\u7B97\u5B8C\u6210 (${t.total_ms}ms)`, "success");
        } else if (t.cached_count > 0 && t.executed_count > 0) {
          toast(`Incremental SSE run: ${t.cached_count} cached, ${t.executed_count} recomputed (${t.total_ms}ms)`, "success");
        }
      }
    } catch (err) {
      if (err instanceof DOMException && err.name === "AbortError") {
        return;
      }
      if (seq === _execSeq) {
        toast(err instanceof Error ? err.message : String(err), "error", 5e3);
      }
    } finally {
      if (seq === _execSeq) {
        _activeExecController = null;
        dom.btnRun.classList.remove("is-busy");
        dom.btnForceRun.classList.remove("is-busy");
        dom.btnRefreshLive.classList.remove("is-busy");
        dom.btnRun.disabled = false;
        dom.btnForceRun.disabled = false;
        dom.btnRefreshLive.disabled = false;
      }
    }
  }
  function openPalette(stagePos = null) {
    closeContextMenu();
    const dom = getDom();
    state.paletteStagePos = stagePos;
    dom.paletteInput.value = "";
    _paletteFocusIdx = 0;
    renderPaletteItems("");
    dom.paletteBackdrop.hidden = false;
    dom.paletteInput.focus();
  }
  function renderPaletteItems(query) {
    const dom = getDom();
    _paletteMatches = rankNodeSchemas(state.schemaList, query);
    _paletteFocusIdx = Math.min(_paletteFocusIdx, Math.max(0, _paletteMatches.length - 1));
    dom.paletteList.innerHTML = "";
    _paletteMatches.forEach((s, idx) => {
      const btn = document.createElement("button");
      btn.type = "button";
      btn.className = `palette-row${idx === _paletteFocusIdx ? " is-focused" : ""}`;
      btn.innerHTML = `
      <div>
        <div style="font-weight:600;font-size:12.5px">${esc(s.title)}</div>
        <div style="font-family:var(--mono);font-size:10px;color:var(--ink-3)">${esc(s.subtitle)} \xB7 ${esc(s.standard_ref)}</div>
      </div>
      <span class="mono-chip">${esc(s.category)}</span>
    `;
      btn.addEventListener("mouseenter", () => {
        _paletteFocusIdx = idx;
        dom.paletteList.querySelectorAll(".palette-row").forEach((el, i) => {
          el.classList.toggle("is-focused", i === idx);
        });
      });
      btn.addEventListener("click", () => {
        dom.paletteBackdrop.hidden = true;
        addNode(s.node_type, state.paletteStagePos);
      });
      dom.paletteList.appendChild(btn);
    });
  }
  function exportAuditBundle() {
    const ofp = findOfpResult(state.activeOfpNodeId);
    const ofpUi = ofp?.ui;
    const bundle = {
      schema: "aeroflow-dispatch-audit/2.0",
      exported_utc: (/* @__PURE__ */ new Date()).toISOString(),
      reference_utc: state.referenceUtc,
      audit_hash: state.telemetry?.audit_hash || "UNEXECUTED",
      provenance_ledger: state.provenanceLedger,
      workflow: state.workflow,
      ofp_release: ofpUi || null
    };
    const blob = new Blob([JSON.stringify(bundle, null, 2)], { type: "application/json" });
    const url = URL.createObjectURL(blob);
    const a = document.createElement("a");
    a.href = url;
    a.download = `${(ofpUi?.flight_no || "aeroflow").replace(/[^a-zA-Z0-9_-]/g, "_")}_audit_v2.json`;
    a.click();
    URL.revokeObjectURL(url);
    toast("\u5DF2\u5BFC\u51FA\u653E\u884C\u5BA1\u8BA1\u5305 (.json)", "success");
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
        toast("\u5DF2\u4ECE\u5FEB\u7167\u590D\u73B0\u5B8C\u6574\u7B7E\u6D3E\u5DE5\u4F5C\u6D41", "success");
      } catch (err) {
        toast(`Import failed: ${err instanceof Error ? err.message : String(err)}`, "error");
      }
    };
    reader.readAsText(file, "utf-8");
  }
  function bindEvents() {
    const dom = getDom();
    dom.workflowSelect.addEventListener("change", () => {
      if (dom.workflowSelect.value) {
        loadWorkflowById(dom.workflowSelect.value).catch(
          (e) => toast(e instanceof Error ? e.message : String(e), "error")
        );
      }
    });
    dom.btnRun.addEventListener("click", () => void executeGraph(false, false));
    dom.btnForceRun.addEventListener("click", () => void executeGraph(true, false));
    dom.btnRefreshLive.addEventListener("click", () => void executeGraph(false, true));
    dom.btnOpenOccDesk.addEventListener("click", () => void openOccDeskModal());
    dom.btnRefreshOccDesk.addEventListener("click", () => void refreshOccDeskModal());
    dom.btnCloseOccDesk.addEventListener("click", () => dom.occDeskBackdrop.hidden = true);
    dom.occDeskBackdrop.addEventListener("click", (e) => {
      if (e.target === dom.occDeskBackdrop) dom.occDeskBackdrop.hidden = true;
    });
    dom.btnOpenOfp.addEventListener("click", () => openOfpModal());
    dom.btnOpenReleases.addEventListener("click", () => void openReleasesModal(null));
    dom.rbacBadge.addEventListener("click", () => showAuthModal("", true));
    dom.btnAutoLayout.addEventListener("click", () => void runAutoLayout());
    dom.btnExport.addEventListener("click", exportAuditBundle);
    dom.btnImport.addEventListener("click", () => dom.fileImportInput.click());
    dom.fileImportInput.addEventListener("change", (e) => {
      const inp = e.target;
      importFile(inp.files?.[0]);
      inp.value = "";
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
    dom.btnCancelAuth.addEventListener("click", () => {
      dom.authBackdrop.hidden = true;
    });
    dom.authForm.addEventListener("submit", async (e) => {
      e.preventDefault();
      const uid2 = dom.authUserInput.value.trim();
      const pw = dom.authPassInput.value;
      const key = dom.authKeyInput.value.trim();
      dom.authError.hidden = true;
      try {
        let token = key;
        if (!token && uid2 && pw) {
          const res = await loginWithPasswordApi(uid2, pw);
          token = res.access_token;
        }
        if (!token) {
          dom.authError.textContent = "\u8BF7\u8F93\u5165\u8D26\u53F7\u5BC6\u7801\u6216\u76F4\u63A5\u7C98\u8D34 API Key / Bearer Token\u3002";
          dom.authError.hidden = false;
          return;
        }
        state.apiKey = token;
        sessionStorage.setItem("aeroflow_api_key", token);
        await bootstrapWorkspace();
        dom.authBackdrop.hidden = true;
        dom.authKeyInput.value = "";
        dom.authPassInput.value = "";
        toast(`RBAC \u9274\u6743\u901A\u8FC7 (${state.principal?.role || "OK"})`, "success");
      } catch (err) {
        dom.authError.textContent = err instanceof Error ? err.message : String(err);
        dom.authError.hidden = false;
      }
    });
    document.querySelectorAll(".insp-tab").forEach((btn) => {
      btn.addEventListener("click", () => {
        state.inspectorTab = btn.dataset.tab || "params";
        document.querySelectorAll(".insp-tab").forEach((b) => {
          const active = b.dataset.tab === state.inspectorTab;
          b.classList.toggle("is-active", active);
          b.setAttribute("aria-selected", String(active));
        });
        renderInspector(scheduleAutoRun);
      });
    });
    document.querySelectorAll(".ofp-tab[data-view]").forEach((btn) => {
      btn.addEventListener("click", () => {
        state.ofpViewMode = btn.dataset.view || "structured";
        document.querySelectorAll(".ofp-tab[data-view]").forEach((b) => b.classList.toggle("is-active", b.dataset.view === state.ofpViewMode));
        const res = findOfpResult(state.activeOfpNodeId);
        if (res?.ui) renderOfpModalContent(res.ui);
      });
    });
    dom.btnSaveRelease.addEventListener("click", () => void archiveCurrentRelease());
    dom.btnCopyOfp.addEventListener("click", () => {
      const res = findOfpResult(state.activeOfpNodeId);
      const ofp = res?.ui;
      if (ofp?.ofp_text) {
        navigator.clipboard?.writeText(ofp.ofp_text).then(() => toast("OFP \u5DF2\u590D\u5236", "success"));
      }
    });
    dom.btnExportOfp.addEventListener("click", exportAuditBundle);
    dom.btnCloseOfp.addEventListener("click", () => dom.ofpBackdrop.hidden = true);
    dom.ofpBackdrop.addEventListener("click", (e) => {
      if (e.target === dom.ofpBackdrop) dom.ofpBackdrop.hidden = true;
    });
    document.querySelectorAll(".rel-tab").forEach((btn) => {
      btn.addEventListener("click", () => {
        state.releasesViewTab = btn.dataset.relTab || "releases";
        syncReleaseTabButtons();
        void refreshReleasesModal();
      });
    });
    dom.btnRefreshReleases.addEventListener("click", () => void refreshReleasesModal());
    dom.btnCloseReleases.addEventListener("click", () => dom.releasesBackdrop.hidden = true);
    dom.releasesBackdrop.addEventListener("click", (e) => {
      if (e.target === dom.releasesBackdrop) dom.releasesBackdrop.hidden = true;
    });
    dom.btnPalette.addEventListener("click", () => openPalette(null));
    dom.paletteInput.addEventListener("input", () => {
      _paletteFocusIdx = 0;
      renderPaletteItems(dom.paletteInput.value);
    });
    dom.paletteInput.addEventListener("keydown", (e) => {
      if (e.key === "ArrowDown") {
        e.preventDefault();
        if (_paletteMatches.length > 0) {
          _paletteFocusIdx = (_paletteFocusIdx + 1) % _paletteMatches.length;
          renderPaletteItems(dom.paletteInput.value);
        }
      } else if (e.key === "ArrowUp") {
        e.preventDefault();
        if (_paletteMatches.length > 0) {
          _paletteFocusIdx = (_paletteFocusIdx - 1 + _paletteMatches.length) % _paletteMatches.length;
          renderPaletteItems(dom.paletteInput.value);
        }
      } else if (e.key === "Enter") {
        e.preventDefault();
        const picked = _paletteMatches[_paletteFocusIdx];
        if (picked) {
          dom.paletteBackdrop.hidden = true;
          addNode(picked.node_type, state.paletteStagePos);
        }
      }
    });
    dom.paletteBackdrop.addEventListener("click", (e) => {
      if (e.target === dom.paletteBackdrop) dom.paletteBackdrop.hidden = true;
    });
    dom.btnZoomIn.addEventListener("click", () => zoomCenter(1.15));
    dom.btnZoomOut.addEventListener("click", () => zoomCenter(0.87));
    dom.btnFit.addEventListener("click", fitView);
    dom.btnClearCache.addEventListener("click", async () => {
      await clearCacheApi();
      toast("Execution cache cleared", "info");
    });
    dom.viewport.addEventListener("dragover", (e) => e.preventDefault());
    dom.viewport.addEventListener("drop", (e) => {
      e.preventDefault();
      const f = e.dataTransfer?.files?.[0];
      if (f && f.name.endsWith(".json")) importFile(f);
    });
    dom.viewport.addEventListener("mousedown", (e) => {
      if (e.target.closest(".node-card")) return;
      if (e.button !== 0 && e.button !== 1) return;
      state.panning = { sx: e.clientX, sy: e.clientY, ox: state.view.x, oy: state.view.y };
      dom.viewport.classList.add("is-panning");
    });
    dom.viewport.addEventListener("contextmenu", (e) => {
      if (e.target.closest(".node-card")) return;
      e.preventDefault();
      const pt = screenToStage(e.clientX, e.clientY);
      const dropPos = { x: Math.round(pt.x), y: Math.round(pt.y) };
      showContextMenu(e.clientX, e.clientY, [
        { label: "\u5728\u6B64\u5904\u6DFB\u52A0\u8282\u70B9...", shortcut: "Tab", onSelect: () => openPalette(dropPos) },
        { label: "\u6D41\u5F0F\u6267\u884C\u5DE5\u4F5C\u6D41 (SSE)", shortcut: "Ctrl+\u21B5", onSelect: () => void executeGraph(false, false) },
        { label: "\u5F3A\u5236\u5168\u91CF\u91CD\u7B97", onSelect: () => void executeGraph(true, false) },
        { label: "\u62D3\u6251\u5C42\u7EA7\u81EA\u52A8\u6392\u7248", dividerBefore: true, onSelect: () => void runAutoLayout() },
        { label: "\u9002\u5E94\u753B\u5E03\u89C6\u56FE", shortcut: "F", onSelect: fitView },
        {
          label: "\u6E05\u9664\u8282\u70B9\u6267\u884C\u7F13\u5B58",
          onSelect: () => {
            void clearCacheApi().then(() => toast("Execution cache cleared", "info"));
          }
        }
      ]);
    });
    dom.viewport.addEventListener("dblclick", (e) => {
      if (e.target.closest(".node-card")) return;
      const pt = screenToStage(e.clientX, e.clientY);
      openPalette({ x: Math.round(pt.x), y: Math.round(pt.y) });
    });
    dom.viewport.addEventListener(
      "wheel",
      (e) => {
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
      },
      { passive: false }
    );
    window.addEventListener("mousemove", (e) => {
      if (state.panning) {
        state.view.x = state.panning.ox + (e.clientX - state.panning.sx);
        state.view.y = state.panning.oy + (e.clientY - state.panning.sy);
        applyTransform();
      } else if (state.draggingNode) {
        const pt = screenToStage(e.clientX, e.clientY);
        const nx = Math.round(pt.x - state.draggingNode.ox);
        const ny = Math.round(pt.y - state.draggingNode.oy);
        const node = state.workflow.nodes.find((n) => n.id === state.draggingNode?.nodeId);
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
      if (!editing && e.key === "Tab" && dom.ofpBackdrop.hidden && dom.releasesBackdrop.hidden && dom.occDeskBackdrop.hidden && dom.authBackdrop.hidden) {
        e.preventDefault();
        openPalette(null);
        return;
      }
      if ((e.ctrlKey || e.metaKey) && e.key === "Enter") {
        e.preventDefault();
        void executeGraph(false);
        return;
      }
      if (e.key === "Escape") {
        dom.paletteBackdrop.hidden = true;
        dom.occDeskBackdrop.hidden = true;
        dom.ofpBackdrop.hidden = true;
        dom.releasesBackdrop.hidden = true;
        closeContextMenu();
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
  void init();
})();
//# sourceMappingURL=app.js.map
