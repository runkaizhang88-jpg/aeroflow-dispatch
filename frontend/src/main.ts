/* ==========================================================================
   AeroFlow Dispatch Studio v2.0 — Modular TypeScript Application Entrypoint
   ========================================================================== */

import {
  clearCacheApi,
  executeWorkflowStreamApi,
  fetchHealth,
  fetchPrincipal,
  fetchSchemas,
  fetchWorkflowById,
  fetchWorkflowList,
  getReleaseApi,
  loginWithPasswordApi,
} from "./api";
import {
  addNode,
  applyTransform,
  bezier,
  clearWire,
  fitView,
  initCanvasCallbacks,
  removeNode,
  renderEdges,
  renderNodes,
  runAutoLayout,
  screenToStage,
  setNodeLiveStatus,
  zoomCenter,
} from "./canvas";
import { closeContextMenu, showContextMenu } from "./context_menu";
import { renderInspector } from "./inspector";
import {
  initNationalOccCallbacks,
  renderNationalOccView,
  renderRegulatorView,
} from "./national_occ";
import { initOccDeskCallbacks, refreshOccDeskModal } from "./occ_desk";
import { rankNodeSchemas } from "./sse";
import {
  archiveCurrentRelease,
  initOfpModalCallbacks,
  openOfpModal,
  renderOfpModalContent,
} from "./ofp_modal";
import {
  initReleasesModalCallbacks,
  openReleasesModal,
  refreshReleasesModal,
  syncReleaseTabButtons,
} from "./releases_modal";
import { esc, findOfpResult, getDom, safeCssColor, showAuthModal, state, toast } from "./state";
import type { NodeSchema, OFPReleaseUI, WorkflowDefinition, WorkspaceMode } from "./types";

/* -------------------- Workspace Mode Switcher (v10.0) -------------------- */

export function setWorkspaceMode(mode: WorkspaceMode): void {
  const dom = getDom();
  state.workspaceMode = mode;
  dom.studioWorkspace.hidden = mode !== "studio";
  dom.nationalOccView.hidden = mode !== "occ";
  dom.regulatorView.hidden = mode !== "regulator";

  const pairs: Array<[HTMLButtonElement, WorkspaceMode]> = [
    [dom.modeBtnStudio, "studio"],
    [dom.modeBtnOcc, "occ"],
    [dom.modeBtnRegulator, "regulator"],
  ];
  for (const [btn, m] of pairs) {
    const active = m === mode;
    btn.classList.toggle("is-active", active);
    btn.setAttribute("aria-selected", String(active));
  }

  if (mode === "occ") {
    void renderNationalOccView(dom.nationalOccView);
  } else if (mode === "regulator") {
    void renderRegulatorView(dom.regulatorView);
  } else {
    requestAnimationFrame(() => requestAnimationFrame(renderEdges));
  }
}

/* -------------------- Bootstrap & Data Loading -------------------- */

async function bootstrapWorkspace(): Promise<void> {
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

function updateRbacBadge(): void {
  const dom = getDom();
  if (!state.principal) {
    dom.rbacBadge.textContent = "GUEST";
    return;
  }
  dom.rbacBadge.textContent = state.principal.role;
  dom.rbacBadge.title = `${state.principal.name} (${state.principal.user_id}) · ${state.principal.role} · License ${state.principal.license_no} — 点击切换身份令牌`;
}

async function init(): Promise<void> {
  initCanvasCallbacks({
    onRenderInspector: () => renderInspector(scheduleAutoRun),
    onScheduleAutoRun: scheduleAutoRun,
    onOpenOfp: (nid) => openOfpModal(nid),
  });
  initOfpModalCallbacks({
    onReloadAndRecompute: async () => {
      await loadSchemas(true);
      await executeGraph(true, false);
    },
    onOpenReleasesWithId: (rid) => {
      void openReleasesModal(rid);
    },
  });
  initReleasesModalCallbacks({
    onReplayWorkflow: async (wf) => {
      setWorkspaceMode("studio");
      setWorkflow(wf);
      await executeGraph(true, false);
      requestAnimationFrame(() => requestAnimationFrame(fitView));
    },
  });
  initOccDeskCallbacks({
    onLoadPreset: async (wfId) => {
      setWorkspaceMode("studio");
      await loadWorkflowById(wfId);
    },
    onOpenReleaseSignoff: async (rid) => {
      await openReleasesModal(rid);
    },
  });
  initNationalOccCallbacks({
    onLoadPresetInStudio: async (wfId) => {
      setWorkspaceMode("studio");
      await loadWorkflowById(wfId);
    },
    onReplayReleaseInStudio: async (releaseId) => {
      try {
        const res = await getReleaseApi(releaseId);
        if (res?.release?.workflow) {
          setWorkspaceMode("studio");
          setWorkflow(res.release.workflow);
          await executeGraph(true, false);
          requestAnimationFrame(() => requestAnimationFrame(fitView));
        } else {
          toast(`放行单 ${releaseId} 未包含可复现工作流快照`, "info");
        }
      } catch (err) {
        toast(`载入放行单失败: ${err instanceof Error ? err.message : String(err)}`, "error");
      }
    },
    onOpenReleaseSignoff: async (rid) => {
      await openReleasesModal(rid);
    },
    onSwitchToStudio: () => setWorkspaceMode("studio"),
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
    toast(`Init failed: ${err instanceof Error ? err.message : String(err)}`, "error", 5000);
  }
}

async function loadSchemas(reload = false): Promise<void> {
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

async function loadWorkflowList(): Promise<void> {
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

async function loadWorkflowById(id: string): Promise<void> {
  const wf = await fetchWorkflowById(id);
  setWorkflow(wf);
  await executeGraph(false, false);
  requestAnimationFrame(() => requestAnimationFrame(fitView));
}

function setWorkflow(wf: WorkflowDefinition): void {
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
  const dom = getDom();
  dom.hudScenarioName.textContent = state.workflow.name;
  dom.hudReleaseDot.className = "hud-scenario-dot";

  renderNodes();
  requestAnimationFrame(() => {
    renderEdges();
    renderInspector(scheduleAutoRun);
  });
}

/* -------------------- Module Rail & Socket Legend -------------------- */

function renderModuleRail(): void {
  const dom = getDom();
  const q = dom.moduleSearch.value.trim().toLowerCase();
  const groups = new Map<string, NodeSchema[]>();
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

function renderSocketLegend(): void {
  const el = getDom().socketLegend;
  el.innerHTML = "";
  for (const meta of Object.values(state.socketTypes)) {
    const span = document.createElement("span");
    span.className = "legend-item";
    span.innerHTML = `<span class="legend-dot" style="background:${safeCssColor(meta.color)}"></span><span>${esc(meta.label_zh)}</span>`;
    el.appendChild(span);
  }
}

/* -------------------- Execution -------------------- */

let _activeExecController: AbortController | null = null;
let _execSeq = 0;
let _paletteMatches: NodeSchema[] = [];
let _paletteFocusIdx = 0;

function abortActiveExecution(): void {
  if (_activeExecController) {
    _activeExecController.abort();
    _activeExecController = null;
  }
}

function scheduleAutoRun(): void {
  if (!getDom().chkAutoRun.checked) return;
  if (state.autoTimer !== null) window.clearTimeout(state.autoTimer);
  state.autoTimer = window.setTimeout(() => {
    void executeGraph(false, false);
  }, 320);
}

async function executeGraph(force = false, refreshExternal = false): Promise<void> {
  // Abort any in-flight superseded SSE stream cleanly before launching the latest run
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
          dom.telemetryPill.innerHTML = `<span class="tele-run">SSE ${ev.index || 0}/${ev.total || state.workflow.nodes.length}</span><span>·</span><span>${esc(ev.title || ev.node_type || "")}</span>`;
        } else if (ev.event === "node_done" && ev.node_id) {
          setNodeLiveStatus(
            ev.node_id,
            ev.cache_hit ? "cached" : "executed",
            ev.cache_hit ? "CACHE" : `${ev.duration_ms ?? 0}ms`
          );
        } else if (ev.event === "node_error" && ev.node_id) {
          setNodeLiveStatus(ev.node_id, "error", "ERR");
        } else if (ev.event === "coupled_iteration") {
          dom.telemetryPill.innerHTML = `<span class="tele-run">COUPLED IT#${ev.iteration || 1}</span><span>·</span><span>Δ${ev.delta_tow_kg ?? 0}kg</span>`;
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
        <span>·</span>
        <span>${t.total_ms}ms</span>
        <span>·</span>
        <span>#${esc(t.audit_hash.slice(0, 6))}</span>
      `;
      if (refreshExternal) {
        toast(`外部实况已刷新并流式重算完成 (${t.total_ms}ms)`, "success");
      } else if (t.cached_count > 0 && t.executed_count > 0) {
        toast(`Incremental SSE run: ${t.cached_count} cached, ${t.executed_count} recomputed (${t.total_ms}ms)`, "success");
      }
    }
  } catch (err) {
    if (err instanceof DOMException && err.name === "AbortError") {
      return;
    }
    if (seq === _execSeq) {
      toast(err instanceof Error ? err.message : String(err), "error", 5000);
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

/* -------------------- Command Palette (Tab / Ctrl+K / Double-Click) -------------------- */

function openPalette(stagePos: { x: number; y: number } | null = null): void {
  closeContextMenu();
  const dom = getDom();
  state.paletteStagePos = stagePos;
  dom.paletteInput.value = "";
  _paletteFocusIdx = 0;
  renderPaletteItems("");
  dom.paletteBackdrop.hidden = false;
  dom.paletteInput.focus();
}

function renderPaletteItems(query: string): void {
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
        <div style="font-family:var(--mono);font-size:10px;color:var(--ink-3)">${esc(s.subtitle)} · ${esc(s.standard_ref)}</div>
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

/* -------------------- Export / Import -------------------- */

function exportAuditBundle(): void {
  const ofp = findOfpResult(state.activeOfpNodeId);
  const ofpUi = ofp?.ui as unknown as OFPReleaseUI | undefined;
  const bundle = {
    schema: "aeroflow-dispatch-audit/2.0",
    exported_utc: new Date().toISOString(),
    reference_utc: state.referenceUtc,
    audit_hash: state.telemetry?.audit_hash || "UNEXECUTED",
    provenance_ledger: state.provenanceLedger,
    workflow: state.workflow,
    ofp_release: ofpUi || null,
  };
  const blob = new Blob([JSON.stringify(bundle, null, 2)], { type: "application/json" });
  const url = URL.createObjectURL(blob);
  const a = document.createElement("a");
  a.href = url;
  a.download = `${(ofpUi?.flight_no || "aeroflow").replace(/[^a-zA-Z0-9_-]/g, "_")}_audit_v2.json`;
  a.click();
  URL.revokeObjectURL(url);
  toast("已导出放行审计包 (.json)", "success");
}

function importFile(file: File | undefined): void {
  if (!file) return;
  const reader = new FileReader();
  reader.onload = async () => {
    try {
      const parsed = JSON.parse(String(reader.result)) as { workflow?: WorkflowDefinition } & WorkflowDefinition;
      const wf = parsed.workflow || parsed;
      if (!Array.isArray(wf.nodes) || !Array.isArray(wf.edges)) throw new Error("Invalid workflow JSON");
      setWorkflow(wf);
      await executeGraph(true, false);
      requestAnimationFrame(() => requestAnimationFrame(fitView));
      toast("已从快照复现完整签派工作流", "success");
    } catch (err) {
      toast(`Import failed: ${err instanceof Error ? err.message : String(err)}`, "error");
    }
  };
  reader.readAsText(file, "utf-8");
}

/* -------------------- Event Bindings -------------------- */

function bindEvents(): void {
  const dom = getDom();

  dom.workflowSelect.addEventListener("change", () => {
    if (dom.workflowSelect.value) {
      loadWorkflowById(dom.workflowSelect.value).catch((e) =>
        toast(e instanceof Error ? e.message : String(e), "error")
      );
    }
  });
  dom.modeBtnStudio.addEventListener("click", () => setWorkspaceMode("studio"));
  dom.modeBtnOcc.addEventListener("click", () => setWorkspaceMode("occ"));
  dom.modeBtnRegulator.addEventListener("click", () => setWorkspaceMode("regulator"));
  dom.btnRun.addEventListener("click", () => void executeGraph(false, false));
  dom.btnForceRun.addEventListener("click", () => void executeGraph(true, false));
  dom.btnRefreshLive.addEventListener("click", () => void executeGraph(false, true));
  dom.btnOpenOccDesk.addEventListener("click", () => setWorkspaceMode("occ"));
  dom.btnRefreshOccDesk.addEventListener("click", () => void refreshOccDeskModal());
  dom.btnCloseOccDesk.addEventListener("click", () => (dom.occDeskBackdrop.hidden = true));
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
    const inp = e.target as HTMLInputElement;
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

  // Auth modal (Password Session JWT login OR API Key / OIDC Bearer Token)
  dom.btnCancelAuth.addEventListener("click", () => {
    dom.authBackdrop.hidden = true;
  });
  dom.authForm.addEventListener("submit", async (e) => {
    e.preventDefault();
    const uid = dom.authUserInput.value.trim();
    const pw = dom.authPassInput.value;
    const key = dom.authKeyInput.value.trim();
    dom.authError.hidden = true;
    try {
      let token = key;
      if (!token && uid && pw) {
        const res = await loginWithPasswordApi(uid, pw);
        token = res.access_token;
      }
      if (!token) {
        dom.authError.textContent = "请输入账号密码或直接粘贴 API Key / Bearer Token。";
        dom.authError.hidden = false;
        return;
      }
      state.apiKey = token;
      sessionStorage.setItem("aeroflow_api_key", token);
      await bootstrapWorkspace();
      dom.authBackdrop.hidden = true;
      dom.authKeyInput.value = "";
      dom.authPassInput.value = "";
      toast(`RBAC 鉴权通过 (${state.principal?.role || "OK"})`, "success");
    } catch (err) {
      dom.authError.textContent = err instanceof Error ? err.message : String(err);
      dom.authError.hidden = false;
    }
  });

  // Inspector tabs
  document.querySelectorAll<HTMLElement>(".insp-tab").forEach((btn) => {
    btn.addEventListener("click", () => {
      state.inspectorTab = (btn.dataset.tab as "params" | "telemetry" | "spec") || "params";
      document.querySelectorAll<HTMLElement>(".insp-tab").forEach((b) => {
        const active = b.dataset.tab === state.inspectorTab;
        b.classList.toggle("is-active", active);
        b.setAttribute("aria-selected", String(active));
      });
      renderInspector(scheduleAutoRun);
    });
  });

  // OFP modal controls
  document.querySelectorAll<HTMLElement>(".ofp-tab[data-view]").forEach((btn) => {
    btn.addEventListener("click", () => {
      state.ofpViewMode =
        (btn.dataset.view as "structured" | "geomap" | "fpl" | "provenance" | "raw") || "structured";
      document
        .querySelectorAll<HTMLElement>(".ofp-tab[data-view]")
        .forEach((b) => b.classList.toggle("is-active", b.dataset.view === state.ofpViewMode));
      const res = findOfpResult(state.activeOfpNodeId);
      if (res?.ui) renderOfpModalContent(res.ui as unknown as OFPReleaseUI);
    });
  });
  dom.btnSaveRelease.addEventListener("click", () => void archiveCurrentRelease());
  dom.btnCopyOfp.addEventListener("click", () => {
    const res = findOfpResult(state.activeOfpNodeId);
    const ofp = res?.ui as unknown as OFPReleaseUI | undefined;
    if (ofp?.ofp_text) {
      navigator.clipboard?.writeText(ofp.ofp_text).then(() => toast("OFP 已复制", "success"));
    }
  });
  dom.btnExportOfp.addEventListener("click", exportAuditBundle);
  dom.btnCloseOfp.addEventListener("click", () => (dom.ofpBackdrop.hidden = true));
  dom.ofpBackdrop.addEventListener("click", (e) => {
    if (e.target === dom.ofpBackdrop) dom.ofpBackdrop.hidden = true;
  });

  // Releases & Dual Sign-Off modal controls
  document.querySelectorAll<HTMLElement>(".rel-tab").forEach((btn) => {
    btn.addEventListener("click", () => {
      state.releasesViewTab = (btn.dataset.relTab as "releases" | "audit") || "releases";
      syncReleaseTabButtons();
      void refreshReleasesModal();
    });
  });
  dom.btnRefreshReleases.addEventListener("click", () => void refreshReleasesModal());
  dom.btnCloseReleases.addEventListener("click", () => (dom.releasesBackdrop.hidden = true));
  dom.releasesBackdrop.addEventListener("click", (e) => {
    if (e.target === dom.releasesBackdrop) dom.releasesBackdrop.hidden = true;
  });

  // Command palette (Ctrl+K / Tab / Double-Click + Arrow/Enter navigation)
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

  // Canvas controls
  dom.btnZoomIn.addEventListener("click", () => zoomCenter(1.15));
  dom.btnZoomOut.addEventListener("click", () => zoomCenter(0.87));
  dom.btnFit.addEventListener("click", fitView);
  dom.btnClearCache.addEventListener("click", async () => {
    await clearCacheApi();
    toast("Execution cache cleared", "info");
  });

  // Drag & drop audit replay
  dom.viewport.addEventListener("dragover", (e) => e.preventDefault());
  dom.viewport.addEventListener("drop", (e) => {
    e.preventDefault();
    const f = e.dataTransfer?.files?.[0];
    if (f && f.name.endsWith(".json")) importFile(f);
  });

  // Canvas pan, right-click context menu & double-click palette
  dom.viewport.addEventListener("mousedown", (e) => {
    if ((e.target as HTMLElement).closest(".node-card")) return;
    if (e.button !== 0 && e.button !== 1) return;
    state.panning = { sx: e.clientX, sy: e.clientY, ox: state.view.x, oy: state.view.y };
    dom.viewport.classList.add("is-panning");
  });
  dom.viewport.addEventListener("contextmenu", (e) => {
    if ((e.target as HTMLElement).closest(".node-card")) return;
    e.preventDefault();
    const pt = screenToStage(e.clientX, e.clientY);
    const dropPos = { x: Math.round(pt.x), y: Math.round(pt.y) };
    showContextMenu(e.clientX, e.clientY, [
      { label: "在此处添加节点...", shortcut: "Tab", onSelect: () => openPalette(dropPos) },
      { label: "流式执行工作流 (SSE)", shortcut: "Ctrl+↵", onSelect: () => void executeGraph(false, false) },
      { label: "强制全量重算", onSelect: () => void executeGraph(true, false) },
      { label: "拓扑层级自动排版", dividerBefore: true, onSelect: () => void runAutoLayout() },
      { label: "适应画布视图", shortcut: "F", onSelect: fitView },
      {
        label: "清除节点执行缓存",
        onSelect: () => {
          void clearCacheApi().then(() => toast("Execution cache cleared", "info"));
        },
      },
    ]);
  });
  dom.viewport.addEventListener("dblclick", (e) => {
    if ((e.target as HTMLElement).closest(".node-card")) return;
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
