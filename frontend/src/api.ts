/* ==========================================================================
   AeroFlow Dispatch Studio — Typed API Client (RBAC, Persistence, Resilience)
   ========================================================================== */

import { parseSseChunks } from "./sse";
import { showAuthModal, state } from "./state";
import type {
  AuditEventRecord,
  ExecuteResponse,
  HealthResponse,
  NodeSchema,
  OFPReleaseUI,
  PersistedReleaseFull,
  PersistedReleaseSummary,
  PrincipalInfo,
  ProvenanceEntry,
  ProviderResilienceTelemetry,
  SocketMeta,
  StreamExecutionEvent,
  WorkflowDefinition,
  WorkflowSummaryItem,
} from "./types";

export async function apiRequest<T>(path: string, opts: RequestInit = {}): Promise<T> {
  const headers: Record<string, string> = {
    "Content-Type": "application/json",
    ...((opts.headers as Record<string, string>) || {}),
  };
  if (state.apiKey) {
    headers["Authorization"] = `Bearer ${state.apiKey}`;
  }
  const resp = await fetch(path, { ...opts, headers });
  const data = (await resp.json().catch(() => ({}))) as Record<string, unknown>;
  if (resp.status === 401) {
    state.apiKey = "";
    sessionStorage.removeItem("aeroflow_api_key");
    showAuthModal(String(data.detail || "API Key / RBAC 令牌验证失败，请重新输入。"), false);
    throw new Error(String(data.detail || "Unauthorized (401)"));
  }
  if (!resp.ok) {
    throw new Error(String(data.detail || `HTTP ${resp.status}`));
  }
  return data as T;
}

export async function fetchHealth(): Promise<HealthResponse> {
  const resp = await fetch("/api/health");
  return (await resp.json()) as HealthResponse;
}

export async function fetchPrincipal(): Promise<PrincipalInfo> {
  return apiRequest<PrincipalInfo>("/api/auth/me");
}

export async function loginWithPasswordApi(
  userId: string,
  password: string
): Promise<{ access_token: string; principal: PrincipalInfo }> {
  const resp = await fetch("/api/auth/login", {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ user_id: userId, password }),
  });
  const data = (await resp.json().catch(() => ({}))) as Record<string, unknown>;
  if (!resp.ok) {
    throw new Error(String(data.detail || `Login failed (HTTP ${resp.status})`));
  }
  return data as unknown as { access_token: string; principal: PrincipalInfo };
}

export async function fetchSchemas(reload = false): Promise<{
  socket_types: Record<string, SocketMeta>;
  categories: string[];
  nodes: NodeSchema[];
}> {
  return reload
    ? apiRequest("/api/nodes/reload", { method: "POST" })
    : apiRequest("/api/nodes");
}

export async function fetchWorkflowList(): Promise<{ workflows: WorkflowSummaryItem[] }> {
  return apiRequest("/api/workflows");
}

export async function fetchWorkflowById(id: string): Promise<WorkflowDefinition> {
  return apiRequest(`/api/workflows/${encodeURIComponent(id)}`);
}

export async function executeWorkflowApi(
  workflow: WorkflowDefinition,
  forceRecompute = false,
  forceRefreshExternal = false
): Promise<ExecuteResponse> {
  return apiRequest<ExecuteResponse>("/api/execute", {
    method: "POST",
    body: JSON.stringify({
      workflow,
      force_recompute: forceRecompute,
      force_refresh_external: forceRefreshExternal,
    }),
  });
}

export async function executeWorkflowStreamApi(
  workflow: WorkflowDefinition,
  forceRecompute = false,
  forceRefreshExternal = false,
  onEvent?: (ev: StreamExecutionEvent) => void,
  signal?: AbortSignal
): Promise<ExecuteResponse> {
  const headers: Record<string, string> = {
    "Content-Type": "application/json",
    Accept: "text/event-stream",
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
      force_refresh_external: forceRefreshExternal,
    }),
  });

  if (resp.status === 401) {
    const data = (await resp.json().catch(() => ({}))) as Record<string, unknown>;
    state.apiKey = "";
    sessionStorage.removeItem("aeroflow_api_key");
    showAuthModal(String(data.detail || "API Key / RBAC 令牌验证失败，请重新输入。"), false);
    throw new Error(String(data.detail || "Unauthorized (401)"));
  }
  if (resp.status === 404 || !resp.body) {
    return executeWorkflowApi(workflow, forceRecompute, forceRefreshExternal);
  }
  if (!resp.ok) {
    const data = (await resp.json().catch(() => ({}))) as Record<string, unknown>;
    throw new Error(String(data.detail || `HTTP ${resp.status}`));
  }

  const reader = resp.body.getReader();
  const decoder = new TextDecoder("utf-8");
  let buffer = "";
  let finalResp: ExecuteResponse | null = null;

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

export async function autoLayoutApi(
  nodes: WorkflowDefinition["nodes"],
  edges: WorkflowDefinition["edges"]
): Promise<Record<string, { x: number; y: number }>> {
  return apiRequest("/api/layout", {
    method: "POST",
    body: JSON.stringify({ nodes, edges }),
  });
}

export async function clearCacheApi(): Promise<{ ok: boolean }> {
  return apiRequest("/api/cache/clear", { method: "POST" });
}

export async function syncAirportsApi(): Promise<{ ok: boolean; meta: Record<string, unknown> }> {
  return apiRequest("/api/data/sync/airports", { method: "POST", body: JSON.stringify({}) });
}

export async function syncNavaidsApi(): Promise<{ ok: boolean; meta: Record<string, unknown> }> {
  return apiRequest("/api/data/sync/navaids", { method: "POST", body: JSON.stringify({}) });
}

export async function fetchResilienceStatus(): Promise<{ providers: Record<string, ProviderResilienceTelemetry> }> {
  return apiRequest("/api/resilience/status");
}

export async function saveReleaseApi(payload: {
  workflow: WorkflowDefinition;
  ofp_release: OFPReleaseUI;
  provenance_ledger: ProvenanceEntry[];
  audit_hash: string;
  reference_utc?: string | null;
}): Promise<{ ok: boolean; release: PersistedReleaseSummary }> {
  return apiRequest("/api/releases", {
    method: "POST",
    body: JSON.stringify(payload),
  });
}

export async function listReleasesApi(limit = 50): Promise<{ releases: PersistedReleaseSummary[] }> {
  return apiRequest(`/api/releases?limit=${limit}`);
}

export async function getReleaseApi(releaseId: string): Promise<{ release: PersistedReleaseFull }> {
  return apiRequest(`/api/releases/${encodeURIComponent(releaseId)}`);
}

export async function signoffReleaseApi(
  releaseId: string,
  payload: {
    role: "DISPATCHER" | "CAPTAIN";
    expected_audit_hash: string;
    signer_name?: string;
    license_no?: string;
    remarks?: string;
  }
): Promise<{ ok: boolean; release: PersistedReleaseFull }> {
  return apiRequest(`/api/releases/${encodeURIComponent(releaseId)}/signoff`, {
    method: "POST",
    body: JSON.stringify(payload),
  });
}

export async function listAuditEventsApi(limit = 80): Promise<{ events: AuditEventRecord[] }> {
  return apiRequest(`/api/audit/events?limit=${limit}`);
}

export async function overrideReleaseCheckApi(
  releaseId: string,
  payload: { check_code: string; justification: string; approver_name?: string; license_no?: string }
): Promise<{ ok: boolean; release: PersistedReleaseFull }> {
  return apiRequest(`/api/releases/${encodeURIComponent(releaseId)}/override`, {
    method: "POST",
    body: JSON.stringify(payload),
  });
}

export async function flightFollowingApi(
  releaseId: string,
  payload: { fix_ident: string; actual_fl: number; actual_efob_kg: number; eta_delta_min?: number; notes?: string }
): Promise<{ ok: boolean; release: PersistedReleaseFull }> {
  return apiRequest(`/api/releases/${encodeURIComponent(releaseId)}/flight-follow`, {
    method: "POST",
    body: JSON.stringify(payload),
  });
}

export async function fetchReleaseFplApi(releaseId: string): Promise<{
  ok: boolean;
  icao_fpl: string;
  aftn_message: string;
  acars_uplink: string;
  items: Record<string, string>;
}> {
  return apiRequest(`/api/releases/${encodeURIComponent(releaseId)}/fpl`);
}

export async function importArinc424Api(
  rawText: string,
  airacCycle = "2613"
): Promise<{ ok: boolean; meta: Record<string, unknown> }> {
  return apiRequest("/api/data/import/arinc424", {
    method: "POST",
    body: JSON.stringify({ raw_text: rawText, airac_cycle: airacCycle }),
  });
}

export async function applyDcsLmcApi(payload: {
  release_id: string;
  pax_delta?: number;
  cargo_delta_kg?: number;
  baggage_delta_kg?: number;
  reason?: string;
}): Promise<{ ok: boolean; delta_mass_kg: number; amendment_triggered: boolean; amended_release_id?: string | null }> {
  return apiRequest("/api/occ/dcs/lmc", {
    method: "POST",
    body: JSON.stringify(payload),
  });
}

export async function ingestAcarsOooiApi(payload: {
  release_id: string;
  event: "OUT" | "OFF" | "ON" | "IN";
  fob_kg?: number;
}): Promise<{ ok: boolean; lifecycle_state: string; oooi_event: string }> {
  return apiRequest("/api/occ/telemetry/oooi", {
    method: "POST",
    body: JSON.stringify(payload),
  });
}

export async function fetchFleetTimelineApi(limit = 80): Promise<{
  ok: boolean;
  airline_id: string;
  flights: import("./types").FleetTimelineFlight[];
}> {
  return apiRequest(`/api/occ/fleet/timeline?limit=${encodeURIComponent(String(limit))}`);
}

export async function computeBlastRadiusApi(payload: {
  airport_icao?: string;
  runway_ident?: string;
  aircraft_reg?: string;
}): Promise<import("./types").BlastRadiusResponse> {
  return apiRequest("/api/occ/blast-radius", {
    method: "POST",
    body: JSON.stringify(payload),
  });
}

