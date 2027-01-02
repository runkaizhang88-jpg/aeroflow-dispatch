/* ==========================================================================
   AeroFlow Dispatch Studio — Typed Application State, DOM Registry & Helpers
   ========================================================================== */

import type {
  ExecutionTelemetry,
  HealthResponse,
  NodeExecutionResult,
  NodeSchema,
  PrincipalInfo,
  ProvenanceEntry,
  SocketMeta,
  WorkflowDefinition,
  WorkflowSummaryItem,
  WorkspaceMode,
} from "./types";

export interface DraggingNodeState {
  nodeId: string;
  el: HTMLDivElement;
  ox: number;
  oy: number;
}

export interface PanningState {
  sx: number;
  sy: number;
  ox: number;
  oy: number;
}

export interface ConnectingState {
  nid: string;
  port: string;
  type: string;
  color: string;
  sx: number;
  sy: number;
}

export interface AppState {
  socketTypes: Record<string, SocketMeta>;
  categories: string[];
  schemas: Record<string, NodeSchema>;
  schemaList: NodeSchema[];
  workflows: WorkflowSummaryItem[];
  workflow: WorkflowDefinition;
  results: Record<string, NodeExecutionResult>;
  telemetry: ExecutionTelemetry | null;
  provenanceLedger: ProvenanceEntry[];
  referenceUtc: string | null;
  health: HealthResponse | null;
  principal: PrincipalInfo | null;
  apiKey: string;
  workspaceMode: WorkspaceMode;
  selectedNodeId: string | null;
  inspectorTab: "params" | "telemetry" | "spec";
  inspectorOpen: boolean;
  ofpViewMode: "structured" | "geomap" | "fpl" | "provenance" | "raw";
  activeOfpNodeId: string | null;
  releasesViewTab: "releases" | "audit";
  selectedReleaseId: string | null;
  view: { x: number; y: number; zoom: number };
  connecting: ConnectingState | null;
  panning: PanningState | null;
  draggingNode: DraggingNodeState | null;
  paletteStagePos: { x: number; y: number } | null;
  autoTimer: number | null;
}

export const state: AppState = {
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
  workspaceMode: "studio",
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
  autoTimer: null,
};

function reqEl<T extends HTMLElement | SVGElement>(id: string): T {
  const el = document.getElementById(id);
  if (!el) throw new Error(`Missing required DOM element #${id}`);
  return el as unknown as T;
}

export interface DomRegistry {
  brandVer: HTMLElement;
  workflowSelect: HTMLSelectElement;
  modeBtnStudio: HTMLButtonElement;
  modeBtnOcc: HTMLButtonElement;
  modeBtnRegulator: HTMLButtonElement;
  studioWorkspace: HTMLElement;
  nationalOccView: HTMLElement;
  regulatorView: HTMLElement;
  btnRun: HTMLButtonElement;
  btnForceRun: HTMLButtonElement;
  btnRefreshLive: HTMLButtonElement;
  chkAutoRun: HTMLInputElement;
  btnOpenOccDesk: HTMLButtonElement;
  btnOpenOfp: HTMLButtonElement;
  btnOpenReleases: HTMLButtonElement;
  telemetryPill: HTMLElement;
  rbacBadge: HTMLButtonElement;
  btnAutoLayout: HTMLButtonElement;
  btnImport: HTMLButtonElement;
  btnExport: HTMLButtonElement;
  btnReload: HTMLButtonElement;
  btnToggleInspector: HTMLButtonElement;
  fileImportInput: HTMLInputElement;
  moduleCount: HTMLElement;
  moduleSearch: HTMLInputElement;
  moduleList: HTMLElement;
  viewport: HTMLElement;
  stage: HTMLElement;
  edgesGroup: SVGGElement;
  tempWire: SVGPathElement;
  nodesLayer: HTMLElement;
  hudReleaseDot: HTMLElement;
  hudScenarioName: HTMLElement;
  btnZoomOut: HTMLButtonElement;
  btnZoomIn: HTMLButtonElement;
  zoomReadout: HTMLElement;
  btnFit: HTMLButtonElement;
  btnClearCache: HTMLButtonElement;
  btnPalette: HTMLButtonElement;
  socketLegend: HTMLElement;
  toastStack: HTMLElement;
  inspector: HTMLElement;
  inspTitle: HTMLElement;
  inspSub: HTMLElement;
  inspectorContent: HTMLElement;
  paletteBackdrop: HTMLElement;
  paletteInput: HTMLInputElement;
  paletteList: HTMLElement;
  occDeskBackdrop: HTMLElement;
  occDeskBody: HTMLElement;
  btnRefreshOccDesk: HTMLButtonElement;
  btnCloseOccDesk: HTMLButtonElement;
  ofpBackdrop: HTMLElement;
  ofpModalBadge: HTMLElement;
  ofpModalTitle: HTMLElement;
  ofpModalBody: HTMLElement;
  btnSaveRelease: HTMLButtonElement;
  btnCopyOfp: HTMLButtonElement;
  btnExportOfp: HTMLButtonElement;
  btnCloseOfp: HTMLButtonElement;
  releasesBackdrop: HTMLElement;
  releasesModalBody: HTMLElement;
  btnRefreshReleases: HTMLButtonElement;
  btnCloseReleases: HTMLButtonElement;
  authBackdrop: HTMLElement;
  authForm: HTMLFormElement;
  authUserInput: HTMLInputElement;
  authPassInput: HTMLInputElement;
  authKeyInput: HTMLInputElement;
  authError: HTMLElement;
  btnCancelAuth: HTMLButtonElement;
}

let _dom: DomRegistry | null = null;

export function getDom(): DomRegistry {
  if (!_dom) {
    _dom = {
      brandVer: reqEl<HTMLElement>("brand-ver"),
      workflowSelect: reqEl<HTMLSelectElement>("workflow-select"),
      modeBtnStudio: reqEl<HTMLButtonElement>("mode-btn-studio"),
      modeBtnOcc: reqEl<HTMLButtonElement>("mode-btn-occ"),
      modeBtnRegulator: reqEl<HTMLButtonElement>("mode-btn-regulator"),
      studioWorkspace: reqEl<HTMLElement>("studio-workspace"),
      nationalOccView: reqEl<HTMLElement>("national-occ-view"),
      regulatorView: reqEl<HTMLElement>("regulator-view"),
      btnRun: reqEl<HTMLButtonElement>("btn-run"),
      btnForceRun: reqEl<HTMLButtonElement>("btn-force-run"),
      btnRefreshLive: reqEl<HTMLButtonElement>("btn-refresh-live"),
      chkAutoRun: reqEl<HTMLInputElement>("chk-auto-run"),
      btnOpenOccDesk: reqEl<HTMLButtonElement>("btn-open-occ-desk"),
      btnOpenOfp: reqEl<HTMLButtonElement>("btn-open-ofp"),
      btnOpenReleases: reqEl<HTMLButtonElement>("btn-open-releases"),
      telemetryPill: reqEl<HTMLElement>("telemetry-pill"),
      rbacBadge: reqEl<HTMLButtonElement>("rbac-badge"),
      btnAutoLayout: reqEl<HTMLButtonElement>("btn-auto-layout"),
      btnImport: reqEl<HTMLButtonElement>("btn-import"),
      btnExport: reqEl<HTMLButtonElement>("btn-export"),
      btnReload: reqEl<HTMLButtonElement>("btn-reload"),
      btnToggleInspector: reqEl<HTMLButtonElement>("btn-toggle-inspector"),
      fileImportInput: reqEl<HTMLInputElement>("file-import-input"),
      moduleCount: reqEl<HTMLElement>("module-count"),
      moduleSearch: reqEl<HTMLInputElement>("module-search"),
      moduleList: reqEl<HTMLElement>("module-list"),
      viewport: reqEl<HTMLElement>("canvas-viewport"),
      stage: reqEl<HTMLElement>("canvas-stage"),
      edgesGroup: reqEl<SVGGElement>("edges-group"),
      tempWire: reqEl<SVGPathElement>("temp-wire"),
      nodesLayer: reqEl<HTMLElement>("nodes-layer"),
      hudReleaseDot: reqEl<HTMLElement>("hud-release-dot"),
      hudScenarioName: reqEl<HTMLElement>("hud-scenario-name"),
      btnZoomOut: reqEl<HTMLButtonElement>("btn-zoom-out"),
      btnZoomIn: reqEl<HTMLButtonElement>("btn-zoom-in"),
      zoomReadout: reqEl<HTMLElement>("zoom-readout"),
      btnFit: reqEl<HTMLButtonElement>("btn-fit"),
      btnClearCache: reqEl<HTMLButtonElement>("btn-clear-cache"),
      btnPalette: reqEl<HTMLButtonElement>("btn-palette"),
      socketLegend: reqEl<HTMLElement>("socket-legend"),
      toastStack: reqEl<HTMLElement>("toast-stack"),
      inspector: reqEl<HTMLElement>("inspector"),
      inspTitle: reqEl<HTMLElement>("insp-title"),
      inspSub: reqEl<HTMLElement>("insp-sub"),
      inspectorContent: reqEl<HTMLElement>("inspector-content"),
      paletteBackdrop: reqEl<HTMLElement>("palette-backdrop"),
      paletteInput: reqEl<HTMLInputElement>("palette-input"),
      paletteList: reqEl<HTMLElement>("palette-list"),
      occDeskBackdrop: reqEl<HTMLElement>("occ-desk-backdrop"),
      occDeskBody: reqEl<HTMLElement>("occ-desk-body"),
      btnRefreshOccDesk: reqEl<HTMLButtonElement>("btn-refresh-occ-desk"),
      btnCloseOccDesk: reqEl<HTMLButtonElement>("btn-close-occ-desk"),
      ofpBackdrop: reqEl<HTMLElement>("ofp-backdrop"),
      ofpModalBadge: reqEl<HTMLElement>("ofp-modal-badge"),
      ofpModalTitle: reqEl<HTMLElement>("ofp-modal-title"),
      ofpModalBody: reqEl<HTMLElement>("ofp-modal-body"),
      btnSaveRelease: reqEl<HTMLButtonElement>("btn-save-release"),
      btnCopyOfp: reqEl<HTMLButtonElement>("btn-copy-ofp"),
      btnExportOfp: reqEl<HTMLButtonElement>("btn-export-ofp"),
      btnCloseOfp: reqEl<HTMLButtonElement>("btn-close-ofp"),
      releasesBackdrop: reqEl<HTMLElement>("releases-backdrop"),
      releasesModalBody: reqEl<HTMLElement>("releases-modal-body"),
      btnRefreshReleases: reqEl<HTMLButtonElement>("btn-refresh-releases"),
      btnCloseReleases: reqEl<HTMLButtonElement>("btn-close-releases"),
      authBackdrop: reqEl<HTMLElement>("auth-backdrop"),
      authForm: reqEl<HTMLFormElement>("auth-form"),
      authUserInput: reqEl<HTMLInputElement>("auth-user-input"),
      authPassInput: reqEl<HTMLInputElement>("auth-pass-input"),
      authKeyInput: reqEl<HTMLInputElement>("auth-key-input"),
      authError: reqEl<HTMLElement>("auth-error"),
      btnCancelAuth: reqEl<HTMLButtonElement>("btn-cancel-auth"),
    };
  }
  return _dom;
}

export function esc(val: unknown): string {
  return String(val ?? "")
    .replace(/&/g, "&amp;")
    .replace(/</g, "&lt;")
    .replace(/>/g, "&gt;")
    .replace(/"/g, "&quot;")
    .replace(/'/g, "&#39;");
}

const SAFE_CSS_COLOR_RE = /^(#[0-9a-fA-F]{3,8}|var\(--[a-zA-Z0-9-]+\)|rgba?\(\s*\d{1,3}\s*,\s*\d{1,3}\s*,\s*\d{1,3}(?:\s*,\s*(?:0|1|0?\.\d+))?\s*\))$/;

export function safeCssColor(val: unknown, fallback = "#38bdf8"): string {
  const s = String(val ?? "").trim();
  return SAFE_CSS_COLOR_RE.test(s) ? s : fallback;
}

export function toast(msg: string, kind: "info" | "success" | "error" = "info", ttl = 2800): void {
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

export function shortUtc(ts: string | null | undefined): string {
  if (!ts) return "-";
  return String(ts).replace(/^\d{4}-/, "").replace(/:\d{2}Z$/, "Z");
}

export function uid(prefix = "n"): string {
  return `${prefix}_${Math.random().toString(36).slice(2, 8)}`;
}

export function findOfpResult(preferredNodeId: string | null = null): NodeExecutionResult | null {
  if (preferredNodeId && state.results[preferredNodeId]?.node_type === "OFPBuilder") {
    return state.results[preferredNodeId];
  }
  return Object.values(state.results).find((r) => r.node_type === "OFPBuilder") || null;
}

export function showAuthModal(msg = "", allowCancel = false): void {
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
