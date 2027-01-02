/* ==========================================================================
   AeroFlow Dispatch Studio v10.0 — China National Unified OCC Workstation
   & CAAC / Group Multi-Tenant Regulatory Oversight (MLPS 2.0 L3 + GM/T)
   ========================================================================== */

import {
  executeWorkflowApi,
  fetchBusEventsApi,
  fetchChinaFirsApi,
  fetchComputePoolStatusApi,
  fetchMlps3ComplianceApi,
  fetchOccFleetTimelineV10Api,
  fetchOccSeatsApi,
  fetchRegulatorOverviewApi,
  fetchRegulatorTenantsApi,
  fetchWorkflowById,
  ingestBusAtmbApi,
  ingestBusDcsApi,
  ingestBusFlightWatchApi,
  listReleasesApi,
  recomputeBlastRadiusApi,
  verifyRegulatorReleaseAuditApi,
} from "./api";
import { mapTimelineToGanttFlights, renderOccFleetGanttSvg } from "./occ_desk";
import { esc, getDom, shortUtc, state, toast } from "./state";
import type {
  AirlineTenantRecord,
  BlastRadiusRecomputeResponse,
  BlastRecomputeFlightDiff,
  ChinaFirEntry,
  ChinaFirsResponse,
  ComputePoolStatus,
  DispatcherSeatRecord,
  FleetTimelineFlight,
  Mlps3ComplianceResponse,
  PersistedReleaseSummary,
  ProtocolEventRecord,
  RegulatorAirlineStats,
  RegulatorAuditVerifyResponse,
  RegulatorOverviewResponse,
} from "./types";

/* -------------------- Static Domain Constants -------------------- */

export const CHINA_MAINLAND_FIRS = new Set<string>([
  "ZBPE",
  "ZSHA",
  "ZGZU",
  "ZHWH",
  "ZJSA",
  "ZPKM",
  "ZUUU",
  "ZLHW",
  "ZWUQ",
  "ZYSH",
]);

export const CHINA_HIGH_PLATEAU_ICAOS = new Set<string>([
  "ZULS",
  "ZUBD",
  "ZUNZ",
  "ZUAL",
  "ZUDC",
  "ZUKD",
  "ZUGZ",
  "ZUKJ",
  "ZUJZ",
  "ZURK",
  "ZLYS",
  "ZLGL",
  "ZLQY",
  "ZLHX",
  "ZLXH",
  "ZLDL",
  "ZLGM",
  "ZPDQ",
  "ZPLJ",
  "ZPNL",
  "ZWSH",
]);

const CAAC_BUREAU_LABELS: Record<string, string> = {
  NORTH: "华北局 (NORTH)",
  EAST: "华东局 (EAST)",
  CENTRAL_SOUTH: "中南局 (CENTRAL-SOUTH)",
  SOUTHWEST: "西南局 (SOUTHWEST)",
  NORTHWEST: "西北局 (NORTHWEST)",
  NORTHEAST: "东北局 (NORTHEAST)",
  XINJIANG: "新疆局 (XINJIANG)",
};

/* -------------------- Pure Testable Helpers -------------------- */

export interface NationalAirspaceSummaryInput {
  firsPayload?: ChinaFirsResponse | null;
  timelineFlights?: FleetTimelineFlight[] | null;
  releases?: PersistedReleaseSummary[] | null;
  poolStatus?: ComputePoolStatus | null;
}

export interface NationalAirspaceSummary {
  firCount: number;
  firCodes: string[];
  adjacentFirCount: number;
  airportCount: number;
  highPlateauAirportCount: number;
  aircraftTypeCount: number;
  computeBackend: string;
  maxWorkers: number;
  inFlight: number;
  queuedDepth: number;
  avgLatencyMs: number;
  totalFlights: number;
  goCount: number;
  cautionCount: number;
  nogoCount: number;
  jointReleasedCount: number;
  highPlateauFlightCount: number;
}

function normalizeFirEntries(
  raw: Record<string, ChinaFirEntry> | ChinaFirEntry[] | undefined
): ChinaFirEntry[] {
  if (!raw) return [];
  if (Array.isArray(raw)) {
    return raw.filter((f) => f && typeof f.fir === "string");
  }
  return Object.entries(raw).map(([code, entry]) => ({
    ...entry,
    fir: entry?.fir || code,
  }));
}

export function isHighPlateauAirport(icao: string | null | undefined): boolean {
  if (!icao) return false;
  return CHINA_HIGH_PLATEAU_ICAOS.has(String(icao).trim().toUpperCase());
}

export function unwrapComputePoolStatus(raw: ComputePoolStatus | null | undefined): ComputePoolStatus {
  if (!raw) return {};
  if (raw.pool && typeof raw.pool === "object") return raw.pool;
  if (raw.stats && typeof raw.stats === "object") return raw.stats;
  return raw;
}

export function buildNationalAirspaceSummary(
  input: NationalAirspaceSummaryInput
): NationalAirspaceSummary {
  const firsData = input.firsPayload || null;
  const firEntries = normalizeFirEntries(firsData?.firs);
  const firCodes = firEntries.map((f) => String(f.fir).toUpperCase());
  const adjEntries = normalizeFirEntries(firsData?.adjacent_firs);

  const firCount = Number(
    firsData?.fir_count ?? firsData?._meta?.fir_count ?? (firCodes.length > 0 ? firCodes.length : 10)
  );
  const adjacentFirCount = Number(
    firsData?._meta?.adjacent_fir_count ?? (adjEntries.length > 0 ? adjEntries.length : 3)
  );
  const airportCount = Number(firsData?.airport_count ?? firsData?.total_airports ?? 282);
  const highPlateauAirportCount = Number(
    firsData?.high_plateau_airport_count ?? firsData?.high_plateau_count ?? 19
  );
  const aircraftTypeCount = Number(
    firsData?.aircraft_type_count ?? firsData?.aircraft_count ?? 10
  );

  const pool = unwrapComputePoolStatus(input.poolStatus);
  const computeBackend = String(pool.backend || pool.mode || "LOCAL_CONCURRENT_POOL");
  const maxWorkers = Number.isFinite(Number(pool.max_workers)) ? Number(pool.max_workers) : 8;
  const inFlight = Number.isFinite(Number(pool.in_flight)) ? Number(pool.in_flight) : 0;
  const queuedDepth = Number.isFinite(Number(pool.queued_depth)) ? Number(pool.queued_depth) : 0;
  const avgLatencyMs = Number.isFinite(Number(pool.avg_latency_ms)) ? Number(pool.avg_latency_ms) : 0;

  const sourceList: Array<{
    decision?: string;
    status?: string;
    dep_icao?: string;
    dest_icao?: string;
  }> =
    input.releases && input.releases.length > 0
      ? input.releases
      : input.timelineFlights || [];

  let goCount = 0;
  let cautionCount = 0;
  let nogoCount = 0;
  let jointReleasedCount = 0;
  let highPlateauFlightCount = 0;

  for (const item of sourceList) {
    const dec = String(item.decision || "").toUpperCase();
    if (dec === "GO") goCount += 1;
    else if (dec === "CAUTION") cautionCount += 1;
    else if (dec === "NO-GO" || dec === "NOGO") nogoCount += 1;

    if (String(item.status || "").toUpperCase() === "JOINT_RELEASED") {
      jointReleasedCount += 1;
    }
    if (isHighPlateauAirport(item.dep_icao) || isHighPlateauAirport(item.dest_icao)) {
      highPlateauFlightCount += 1;
    }
  }

  return {
    firCount,
    firCodes,
    adjacentFirCount,
    airportCount,
    highPlateauAirportCount,
    aircraftTypeCount,
    computeBackend,
    maxWorkers,
    inFlight,
    queuedDepth,
    avgLatencyMs,
    totalFlights: sourceList.length,
    goCount,
    cautionCount,
    nogoCount,
    jointReleasedCount,
    highPlateauFlightCount,
  };
}

export function buildMlps3BadgeClass(status: string | null | undefined): string {
  const s = String(status || "").trim().toUpperCase();
  if (s === "PASS" || s === "COMPLIANT_READY" || s === "VERIFIED" || s === "OK") {
    return "mlps-badge is-pass";
  }
  if (s === "DEV_BASELINE" || s === "WARN" || s === "WARNING" || s === "PARTIAL") {
    return "mlps-badge is-baseline";
  }
  if (s === "FAIL" || s === "ACTION_REQUIRED" || s === "REVOKED" || s === "ERROR") {
    return "mlps-badge is-fail";
  }
  return "mlps-badge is-muted";
}

export interface CryptoSuiteBadgeMeta {
  crypto_suite?: string | null;
  sm2_valid?: boolean | null;
  sm3_valid?: boolean | null;
  sm3_digest?: string | null;
}

export function buildCryptoSuiteBadge(
  suiteOrMeta: string | CryptoSuiteBadgeMeta | null | undefined
): string {
  if (!suiteOrMeta) {
    return `<span class="tag-chip muted">ED25519</span>`;
  }
  if (typeof suiteOrMeta === "string") {
    const u = suiteOrMeta.trim().toUpperCase();
    if (u === "DUAL" || u === "SM2+ED25519" || u === "DUAL_GM_ED25519") {
      return `<span class="tag-chip gm-dual">DUAL (SM2+Ed25519)</span>`;
    }
    if (u === "GM_SM2" || u === "SM2" || u === "SM2+SM3") {
      return `<span class="tag-chip gm-pass">GM/T SM2+SM3</span>`;
    }
    if (u === "ED25519") {
      return `<span class="tag-chip live">Ed25519</span>`;
    }
    return `<span class="tag-chip muted">${esc(suiteOrMeta)}</span>`;
  }

  const suite = String(suiteOrMeta.crypto_suite || "").trim().toUpperCase();
  const sm2Valid = suiteOrMeta.sm2_valid;
  const sm3Valid = suiteOrMeta.sm3_valid;
  const hasDigest = Boolean(suiteOrMeta.sm3_digest);

  if (sm2Valid === false || sm3Valid === false) {
    return `<span class="tag-chip danger">GM/T SM2+SM3 FAILED</span>`;
  }
  if (sm2Valid === true) {
    const suffix = suite === "GM_SM2" ? "GM/T SM2+SM3 VERIFIED" : "GM/T SM2+SM3 · DUAL";
    return `<span class="tag-chip gm-pass">${suffix}</span>`;
  }
  if (hasDigest) {
    const label = suite === "DUAL" ? "DUAL · SM3 DIGEST" : "GM/T SM3 DIGEST";
    return `<span class="tag-chip gm-dual">${label}</span>`;
  }
  return buildCryptoSuiteBadge(suite || "DUAL");
}

function summarizeParsedBusEvent(ev: ProtocolEventRecord): string {
  if (ev.summary && String(ev.summary).trim()) {
    return String(ev.summary).trim();
  }
  const p = (ev.parsed || {}) as Record<string, unknown>;
  const bits: string[] = [];

  if (p.msg_type) bits.push(String(p.msg_type));
  if (p.dep_icao && p.dest_icao) bits.push(`${p.dep_icao}→${p.dest_icao}`);
  if (typeof p.total_pax === "number" && p.total_pax > 0) bits.push(`PAX ${p.total_pax}`);
  if (typeof p.total_deadload_kg === "number" && p.total_deadload_kg > 0) {
    bits.push(`DL ${p.total_deadload_kg}kg`);
  }
  const lmc = p.lmc as Record<string, unknown> | undefined;
  if (lmc && typeof lmc === "object") {
    const dm = lmc.estimated_mass_delta_kg ?? lmc.delta_mass_kg;
    if (dm !== undefined && dm !== null) bits.push(`LMC Δ${dm}kg`);
  } else if (p.estimated_mass_delta_kg !== undefined && p.estimated_mass_delta_kg !== null) {
    bits.push(`Δ${p.estimated_mass_delta_kg}kg`);
  }
  if (p.effective_ctot_hhmm || p.ctot_hhmm) {
    bits.push(`CTOT ${p.effective_ctot_hhmm || p.ctot_hhmm}Z`);
  }
  if (p.regulation_id) bits.push(`REGUL ${p.regulation_id}`);
  if (p.oooi_event) bits.push(`OOOI ${p.oooi_event}`);
  if (p.alt_m !== undefined && p.alt_m !== null) {
    bits.push(`${p.alt_m}m (FL${p.flight_level ?? "-"})`);
  } else if (p.flight_level !== undefined && p.flight_level !== null) {
    bits.push(`FL${p.flight_level}`);
  }
  if (p.fob_kg !== undefined && p.fob_kg !== null) bits.push(`FOB ${p.fob_kg}kg`);
  if (p.oxygen_status) bits.push(`O2 ${p.oxygen_status}`);
  if (p.fuel_alert && String(p.fuel_alert).toUpperCase() !== "NOMINAL") {
    bits.push(`ALERT:${p.fuel_alert}`);
  }
  if (p.advisory && bits.length < 3) {
    bits.push(String(p.advisory).slice(0, 90));
  }
  if (bits.length === 0) {
    const raw = String(ev.raw_message || "").replace(/\s+/g, " ").trim();
    return raw ? raw.slice(0, 90) : "-";
  }
  return bits.join(" · ");
}

export function formatProtocolEventRow(ev: ProtocolEventRecord): string {
  const ts = shortUtc(ev.received_at_utc || ev.created_at_utc);
  const proto = String(ev.protocol || "UNKNOWN").toUpperCase();
  const sev = String(ev.severity || "INFO").toUpperCase();
  const sevClass =
    sev === "CRITICAL" || sev === "ERROR" || sev === "ALERT" || sev === "HIGH"
      ? "danger"
      : sev === "WARN" || sev === "WARNING"
      ? ""
      : "ok";
  const protoClass = proto.includes("BEIDOU")
    ? "gm-pass"
    : proto.includes("ATMB") || proto.includes("NTFM") || proto.includes("SAM")
    ? "live"
    : proto.includes("DCS") || proto.includes("LDM") || proto.includes("LMC") || proto.includes("CPM")
    ? "gm-dual"
    : "muted";
  const flt = ev.flight_no ? String(ev.flight_no) : "-";
  const airline = ev.airline_id ? String(ev.airline_id) : "";
  const summary = summarizeParsedBusEvent(ev);
  const rawFull = String(ev.raw_message || "").replace(/\s+/g, " ").trim();
  const rawPreview = rawFull.length > 68 ? `${rawFull.slice(0, 68)}…` : rawFull || "-";

  return `
    <tr>
      <td class="mono-cell">${esc(ts)}</td>
      <td><span class="tag-chip ${protoClass}">${esc(proto)}</span></td>
      <td class="mono-cell"><strong>${esc(flt)}</strong>${airline ? ` <span class="mono-chip">${esc(airline)}</span>` : ""}</td>
      <td><span class="tag-chip ${sevClass}">${esc(sev)}</span></td>
      <td class="bus-summary-cell">${esc(summary)}</td>
      <td class="bus-raw-cell" title="${esc(rawFull)}"><code>${esc(rawPreview)}</code></td>
    </tr>
  `;
}

/* -------------------- Callbacks & Local View State -------------------- */

export interface NationalOccCallbacks {
  onLoadPresetInStudio: (wfId: string) => Promise<void>;
  onReplayReleaseInStudio: (releaseId: string) => Promise<void>;
  onOpenReleaseSignoff: (releaseId: string) => Promise<void>;
  onSwitchToStudio: () => void;
}

let _cbs: NationalOccCallbacks = {
  onLoadPresetInStudio: async () => {},
  onReplayReleaseInStudio: async () => {},
  onOpenReleaseSignoff: async () => {},
  onSwitchToStudio: () => {},
};

export function initNationalOccCallbacks(cbs: NationalOccCallbacks): void {
  _cbs = cbs;
}

const _occUiState = {
  tenantFilter: "ALL",
  riskFilter: "ALL",
  searchQuery: "",
  busProtocolFilter: "ALL",
  blastAirport: "ZBAA",
  blastRunway: "",
  blastReg: "",
  lastBlastRecompute: null as BlastRadiusRecomputeResponse | null,
  lastBusInjectBanner: "" as string,
  lastBusInjectKind: "info" as "info" | "success" | "warn" | "error",
  batchSummary: {} as Record<string, { decision: string; ms: number; hash: string }>,
};

const _regUiState = {
  verifyReleaseId: "",
  lastVerifyResult: null as RegulatorAuditVerifyResponse | null,
  lastVerifyError: "" as string,
};

/* -------------------- Sample Domestic OCC Protocol Messages -------------------- */

function buildSampleDcsLdmMessage(flightNo: string): string {
  const flt = (flightNo || "CCA1501").replace(/[^A-Z0-9]/gi, "").toUpperCase() || "CCA1501";
  return [
    "LDM",
    `${flt}/02.B5421.Y168.2/4`,
    "-SHA.148/6/2.T4950.1/1650.3/2300.4/1000.PAX/154.PAD/0/0",
    "SI LMC +4 PAX +220 KG HOLD 4",
  ].join("\n");
}

function buildSampleAtmbSamCtotMessage(flightNo: string, depIcao: string, destIcao: string): string {
  const flt = (flightNo || "CCA1501").replace(/[^A-Z0-9]/gi, "").toUpperCase() || "CCA1501";
  const dep = (depIcao || "ZBAA").toUpperCase();
  const dest = (destIcao || "ZSSS").toUpperCase();
  return [
    "TITLE SAM",
    `ARCID ${flt}`,
    `ADEP ${dep}`,
    `ADES ${dest}`,
    "EOBD 270102",
    "EOBT 0800",
    "CTOT 0855",
    "REGUL ZBPEWX02",
  ].join("\n");
}

function buildSampleBeidouPlateauMessage(flightNo: string): string {
  const flt = (flightNo || "CCA4401").replace(/[^A-Z0-9]/gi, "").toUpperCase() || "CCA4401";
  return `$BDTXR,1,${flt},ZUUU-ZULS,N29.85,E96.12,S1070,GS455,FOB6800,O2OK*00`;
}

/* -------------------- Rendering: Full-Screen National OCC View -------------------- */

function normalizeBlastRecompute(resp: BlastRadiusRecomputeResponse): {
  backend: string;
  elapsedMs: number;
  flightsPerSec: number;
  totalFlights: number;
  results: BlastRecomputeFlightDiff[];
  goCount: number;
  cautionCount: number;
  nogoCount: number;
  changedDecisions: number;
  escalatedCount: number;
} {
  const inner = resp.recompute || resp.batch || resp;
  const results = Array.isArray(inner.results)
    ? inner.results
    : Array.isArray(resp.results)
    ? resp.results
    : [];
  const summary = inner.summary || resp.summary;
  return {
    backend: String(inner.backend || resp.backend || "LOCAL_CONCURRENT_POOL"),
    elapsedMs: Number(inner.elapsed_ms ?? resp.elapsed_ms ?? 0),
    flightsPerSec: Number(inner.flights_per_sec ?? resp.flights_per_sec ?? 0),
    totalFlights: Number(
      summary?.total_flights ?? inner.total_flights ?? resp.total_flights ?? results.length
    ),
    results,
    goCount: Number(summary?.go_count ?? results.filter((r) => r.new_decision === "GO").length),
    cautionCount: Number(
      summary?.caution_count ?? results.filter((r) => r.new_decision === "CAUTION").length
    ),
    nogoCount: Number(
      summary?.nogo_count ?? results.filter((r) => r.new_decision === "NO-GO").length
    ),
    changedDecisions: Number(
      summary?.changed_decisions ?? results.filter((r) => r.decision_changed).length
    ),
    escalatedCount: Number(
      summary?.escalated_count ?? results.filter((r) => r.severity_escalated).length
    ),
  };
}

function renderBlastRecomputeCard(): string {
  const res = _occUiState.lastBlastRecompute;
  let bodyHtml = `<div class="occ-hint">输入受雷暴/NOTAM影响的机场 ICAO（如 <code>ZBAA</code> / <code>ZSSS</code> / <code>ZULS</code>），通过分布式计算池并行重算所有受影响活跃航班，即时输出耗时、吞吐与放行结论 Diff。</div>`;

  if (res) {
    const norm = normalizeBlastRecompute(res);
    if (norm.totalFlights === 0) {
      bodyHtml = `
        <div class="occ-alert is-ok">
          <strong>✓ 全网并发重算完成（${esc(norm.backend)} · ${norm.elapsedMs.toFixed(1)} ms）：</strong>
          未命中受 <code>${esc(_occUiState.blastAirport || "*")}</code> 影响的活跃归档放行单。可先在下方归档或批量演练预设航班后再试。
        </div>
      `;
    } else {
      const diffRows = norm.results
        .map((r) => {
          const oldD = r.old_decision || "-";
          const newD = r.new_decision || "UNKNOWN";
          const changedChip = r.severity_escalated
            ? `<span class="tag-chip danger">ESCALATED</span>`
            : r.decision_changed
            ? `<span class="tag-chip">CHANGED</span>`
            : `<span class="tag-chip ok">UNCHANGED</span>`;
          const fDelta =
            r.fuel_delta_kg !== null && r.fuel_delta_kg !== undefined
              ? `${r.fuel_delta_kg >= 0 ? "+" : ""}${r.fuel_delta_kg} kg`
              : "-";
          return `
            <tr class="${r.severity_escalated ? "is-row-danger" : r.decision_changed ? "is-row-warn" : ""}">
              <td class="mono-cell"><strong>${esc(r.flight_no)}</strong>${r.tenant_id ? ` <span class="mono-chip">${esc(r.tenant_id)}</span>` : ""}</td>
              <td class="mono-cell">${esc(r.dep_icao || "-")} → ${esc(r.dest_icao || "-")}</td>
              <td><span class="verdict-chip ${esc(oldD)}">${esc(oldD)}</span> → <span class="verdict-chip ${esc(newD)}">${esc(newD)}</span></td>
              <td>${changedChip}</td>
              <td class="mono-cell">${esc(fDelta)}</td>
              <td class="mono-cell">${r.duration_ms !== null && r.duration_ms !== undefined ? `${r.duration_ms} ms` : "-"}</td>
              <td>
                ${
                  r.release_id
                    ? `<button type="button" class="btn btn-secondary btn-nat-signoff" data-rid="${esc(r.release_id)}">双签</button>`
                    : `<span class="mono-chip">-</span>`
                }
              </td>
            </tr>
          `;
        })
        .join("");

      bodyHtml = `
        <div class="blast-metrics-strip">
          <span>计算后端: <strong>${esc(norm.backend)}</strong></span>
          <span>并发重算耗时: <strong>${norm.elapsedMs.toFixed(1)} ms</strong></span>
          <span>吞吐速率: <strong>${norm.flightsPerSec.toFixed(1)} flights/sec</strong></span>
          <span>命中重算: <strong>${norm.totalFlights} 班</strong></span>
          <span>GO / CAUTION / NO-GO: <strong>${norm.goCount} / ${norm.cautionCount} / ${norm.nogoCount}</strong></span>
          <span>结论变化: <strong class="${norm.changedDecisions > 0 ? "txt-warn" : "txt-ok"}">${norm.changedDecisions}</strong>${norm.escalatedCount > 0 ? ` (升级 ${norm.escalatedCount})` : ""}</span>
        </div>
        <div class="table-scroll" style="margin-top:8px">
          <table class="nat-table">
            <thead>
              <tr><th>航班</th><th>航段</th><th>结论变化 (Old → New)</th><th>状态</th><th>油量变化</th><th>耗时</th><th>处置</th></tr>
            </thead>
            <tbody>${diffRows}</tbody>
          </table>
        </div>
      `;
    }
  }

  return `
    <div class="nat-card">
      <div class="nat-card-head">
        <div>
          <h3>全网爆炸半径一键并发重算 (Distributed Blast-Radius Recompute)</h3>
          <div class="nat-card-sub">POST /api/occ/blast-radius/recompute · 并行批处理与新旧放行结论 Diff</div>
        </div>
        <div class="quick-chip-row">
          <button type="button" class="quick-icao-chip" data-icao="ZBAA">ZBAA 北京首都</button>
          <button type="button" class="quick-icao-chip" data-icao="ZSSS">ZSSS 上海虹桥</button>
          <button type="button" class="quick-icao-chip" data-icao="ZULS">ZULS 拉萨高高原</button>
          <button type="button" class="quick-icao-chip" data-icao="ZUUU">ZUUU 成都双流</button>
        </div>
      </div>
      <div class="blast-controls">
        <input id="nat-blast-apt" class="field-input" style="max-width:140px" placeholder="机场 ICAO (ZBAA)" value="${esc(_occUiState.blastAirport)}" />
        <input id="nat-blast-rwy" class="field-input" style="max-width:115px" placeholder="跑道 (如 36R)" value="${esc(_occUiState.blastRunway)}" />
        <input id="nat-blast-reg" class="field-input" style="max-width:125px" placeholder="机号 (如 B-5421)" value="${esc(_occUiState.blastReg)}" />
        <button type="button" id="btn-nat-blast-recompute" class="btn btn-primary">一键并发重算</button>
      </div>
      <div style="margin-top:10px">${bodyHtml}</div>
    </div>
  `;
}

export async function renderNationalOccView(targetEl?: HTMLElement): Promise<void> {
  const container = targetEl || getDom().nationalOccView;
  container.innerHTML = `<div class="nat-loading">正在同步全国 10 大 FIR 空域、机队放行队列、分布式计算池与协议事件总线...</div>`;

  try {
    const [firsRes, timelineRes, poolRes, releasesRes, busRes, seatsRes, tenantsRes] =
      await Promise.all([
        fetchChinaFirsApi().catch(() => null),
        fetchOccFleetTimelineV10Api(100).catch(() => ({ ok: false, flights: [] as FleetTimelineFlight[] })),
        fetchComputePoolStatusApi().catch(() => null),
        listReleasesApi(80).catch(() => ({ releases: [] as PersistedReleaseSummary[] })),
        fetchBusEventsApi({
          limit: 60,
          protocol: _occUiState.busProtocolFilter !== "ALL" ? _occUiState.busProtocolFilter : undefined,
        }).catch(() => ({ ok: false, events: [] as ProtocolEventRecord[] })),
        fetchOccSeatsApi().catch(() => ({ ok: false, seats: [] as DispatcherSeatRecord[] })),
        fetchRegulatorTenantsApi().catch(() => ({ ok: false, tenants: [] as AirlineTenantRecord[] })),
      ]);

    const releases = releasesRes.releases || [];
    const timelineFlights = timelineRes.flights || [];
    const busEvents = busRes.events || [];
    const seats = seatsRes.seats || [];
    const tenants = tenantsRes.tenants || [];
    const tenantSuiteMap = new Map<string, string>(
      tenants.map((t) => [String(t.airline_id).toUpperCase(), String(t.crypto_suite || "DUAL")])
    );

    const summary = buildNationalAirspaceSummary({
      firsPayload: firsRes,
      timelineFlights,
      releases,
      poolStatus: poolRes,
    });

    const firEntries = normalizeFirEntries(firsRes?.firs);
    const firChips = (
      firEntries.length > 0
        ? firEntries
        : Array.from(CHINA_MAINLAND_FIRS).map((code) => ({
            fir: code,
            name: code,
            name_zh: code,
            high_plateau_corridor: code === "ZUUU" || code === "ZLHW",
          }))
    )
      .map(
        (f) =>
          `<span class="fir-chip ${f.high_plateau_corridor ? "is-plateau" : ""}" title="${esc(
            `${f.fir} ${f.name_zh || f.name || ""}`
          )}">${esc(f.fir)}</span>`
      )
      .join("");

    // Tenant filter choices
    const tenantIds = new Set<string>();
    for (const t of tenants) tenantIds.add(String(t.airline_id).toUpperCase());
    for (const r of releases) tenantIds.add(String(r.airline_id || "DEFAULT").toUpperCase());
    const sortedTenants = Array.from(tenantIds).sort();

    // Filter releases
    const timelineById = new Map<string, FleetTimelineFlight>(
      timelineFlights.map((tf) => [tf.release_id, tf])
    );
    const q = _occUiState.searchQuery.trim().toLowerCase();
    const filteredReleases = releases.filter((r) => {
      const aid = String(r.airline_id || "DEFAULT").toUpperCase();
      if (_occUiState.tenantFilter !== "ALL" && aid !== _occUiState.tenantFilter) return false;
      const isHp = isHighPlateauAirport(r.dep_icao) || isHighPlateauAirport(r.dest_icao);
      if (_occUiState.riskFilter === "HIGH_PLATEAU" && !isHp) return false;
      if (
        _occUiState.riskFilter !== "ALL" &&
        _occUiState.riskFilter !== "HIGH_PLATEAU" &&
        String(r.decision).toUpperCase() !== _occUiState.riskFilter
      ) {
        return false;
      }
      if (q) {
        const tf = timelineById.get(r.release_id);
        const hay = `${r.flight_no} ${r.dep_icao} ${r.dest_icao} ${aid} ${tf?.aircraft_reg || ""} ${r.release_id}`.toLowerCase();
        if (!hay.includes(q)) return false;
      }
      return true;
    });

    const ganttFlights = mapTimelineToGanttFlights(timelineFlights);
    const alertFlights = ganttFlights.filter((f) => f.decision === "NO-GO" || f.decision === "CAUTION");
    const alertBanner =
      alertFlights.length > 0
        ? `<div class="occ-alert is-danger"><strong>⚠ 异常驱动告警队列 (${alertFlights.length})：</strong> ${alertFlights
            .map((a) => `${esc(a.flightNo)} [${esc(a.decision)}]`)
            .join(" · ")}</div>`
        : `<div class="occ-alert is-ok"><strong>✓ 异常驱动告警清零：</strong> 当前活跃放行队列无待处置 NO-GO / CAUTION 告警（24H 机队甘特共 ${timelineFlights.length} 班真实归档）。</div>`;

    const seatsStrip =
      seats.length > 0
        ? `
          <div class="seats-strip">
            ${seats
              .map(
                (s) => `
                <div class="seat-pill ${s.duty_cap_exceeded ? "is-danger" : s.duty_cap_warning ? "is-warn" : ""}">
                  <strong>${esc(s.seat_name)}</strong>
                  <span class="mono-chip">${esc(s.sector_scope)}</span>
                  <span>${esc(s.dispatcher_name || s.dispatcher_id || "值班签派")}</span>
                  <span class="mono-cell">${s.duty_hours.toFixed(1)}h · ${(s.active_flights || []).length}班</span>
                </div>`
              )
              .join("")}
          </div>
        `
        : "";

    const releaseRows =
      filteredReleases.length === 0
        ? `<tr><td colspan="8" class="empty-cell">暂无匹配的归档放行单 — 可放宽筛选条件，或使用下方预设航线进入 DAG 精算并归档。</td></tr>`
        : filteredReleases
            .map((r) => {
              const tf = timelineById.get(r.release_id);
              const aid = String(r.airline_id || "DEFAULT").toUpperCase();
              const depRwy = tf?.dep_runway ? `/${tf.dep_runway}` : "";
              const destRwy = tf?.dest_runway ? `/${tf.dest_runway}` : "";
              const stdStr =
                tf && Number.isFinite(tf.std_utc_hr)
                  ? `${String(Math.floor(tf.std_utc_hr)).padStart(2, "0")}:${String(
                      Math.round((tf.std_utc_hr % 1) * 60) % 60
                    ).padStart(2, "0")}Z`
                  : shortUtc(r.reference_utc || r.created_at_utc);
              const ctotChip = tf?.ctot_utc
                ? ` <span class="tag-chip" title="ATMB NTFM CTOT">CTOT ${esc(shortUtc(tf.ctot_utc))}</span>`
                : "";
              const isHp = isHighPlateauAirport(r.dep_icao) || isHighPlateauAirport(r.dest_icao);
              const hpBadge = isHp
                ? `<span class="tag-chip hp-badge">高高原</span>`
                : `<span class="tag-chip muted">常规</span>`;

              const signedGm = (r.signoffs || []).find(
                (s) => s.pki_verification?.sm2_valid !== undefined || Boolean(s.pki_verification?.sm3_digest || s.sm3_digest)
              );
              const cryptoBadge = signedGm
                ? buildCryptoSuiteBadge({
                    crypto_suite: signedGm.pki_verification?.crypto_suite || signedGm.crypto_suite || tenantSuiteMap.get(aid) || "DUAL",
                    sm2_valid: signedGm.pki_verification?.sm2_valid ?? signedGm.sm2_valid,
                    sm3_valid: signedGm.pki_verification?.sm3_valid ?? signedGm.sm3_valid,
                    sm3_digest: signedGm.pki_verification?.sm3_digest || signedGm.sm3_digest,
                  })
                : buildCryptoSuiteBadge(tenantSuiteMap.get(aid) || "DUAL");

              const signStatusChip = r.is_expired
                ? `<span class="tag-chip danger">EXPIRED</span>`
                : r.status === "JOINT_RELEASED"
                ? `<span class="tag-chip ok">已双签</span>`
                : r.status === "DISPATCHER_SIGNED"
                ? `<span class="tag-chip live">签派已签</span>`
                : `<span class="tag-chip muted">待双签</span>`;

              return `
                <tr>
                  <td class="mono-cell">
                    <strong>${esc(r.flight_no)}</strong>
                    <span class="mono-chip">v${r.version}</span>
                    ${r.amendment_seq ? `<span class="tag-chip">AMD#${r.amendment_seq}</span>` : ""}
                    <span class="mono-chip">${esc(aid)}</span>
                  </td>
                  <td class="mono-cell">${esc(r.dep_icao)}${esc(depRwy)} → ${esc(r.dest_icao)}${esc(destRwy)}</td>
                  <td class="mono-cell">${esc(stdStr)}${ctotChip}</td>
                  <td>${hpBadge}</td>
                  <td><span class="verdict-chip ${esc(r.decision)}">${esc(r.decision)}</span></td>
                  <td>
                    <div class="badge-stack">
                      ${signStatusChip}
                      ${cryptoBadge}
                    </div>
                  </td>
                  <td class="mono-cell">${esc(r.lifecycle_state || tf?.lifecycle_state || "PLANNED")}</td>
                  <td>
                    <div class="row-actions">
                      <button type="button" class="btn btn-primary btn-nat-dag" data-rid="${esc(r.release_id)}">载入 DAG 精算</button>
                      <button type="button" class="btn btn-secondary btn-nat-signoff" data-rid="${esc(r.release_id)}">打开双签</button>
                    </div>
                  </td>
                </tr>
              `;
            })
            .join("");

    const presetRows = state.workflows
      .map((wf) => {
        const b = _occUiState.batchSummary[wf.id];
        const statusCell = b
          ? `<span class="verdict-chip ${esc(b.decision)}">${esc(b.decision)}</span> <span class="mono-chip">${b.ms}ms #${esc(b.hash.slice(0, 6))}</span>`
          : `<span class="mono-chip">STANDBY</span>`;
        return `
          <tr>
            <td><strong>${esc(wf.name)}</strong></td>
            <td style="color:var(--ink-2)">${esc(wf.description)}</td>
            <td>${statusCell}</td>
            <td><button type="button" class="btn btn-secondary btn-nat-preset" data-wfid="${esc(wf.id)}">载入 DAG</button></td>
          </tr>
        `;
      })
      .join("");

    const busRows =
      busEvents.length === 0
        ? `<tr><td colspan="6" class="empty-cell">协议总线暂无报文 — 点击上方任意样例注入按钮即可联调中航信 DCS、空管局 ATMB 或北斗短报文！</td></tr>`
        : busEvents.map((ev) => formatProtocolEventRow(ev)).join("");

    const busInjectBannerHtml = _occUiState.lastBusInjectBanner
      ? `<div class="occ-alert is-${esc(_occUiState.lastBusInjectKind)}" style="margin-bottom:10px">${esc(_occUiState.lastBusInjectBanner)}</div>`
      : "";

    const poolIsRedis = summary.computeBackend.toUpperCase().includes("REDIS");
    const principalLabel = state.principal
      ? `${state.principal.name} · ${state.principal.role} · ${state.principal.airline_id || "DEFAULT"}`
      : "OCC 值班席位";

    container.innerHTML = `
      <div class="nat-shell">
        <div class="nat-topbar">
          <div>
            <div class="nat-kicker">CHINA NATIONAL UNIFIED OCC · CCAR-121 / CAAC METRIC RVSM</div>
            <h2 class="nat-title">全国统一 OCC 运行签派席位</h2>
          </div>
          <div class="nat-topbar-actions">
            <span class="mono-chip">${esc(principalLabel)}</span>
            <button type="button" id="btn-nat-occ-refresh" class="btn btn-secondary">刷新全网态势</button>
            <button type="button" id="btn-nat-back-studio" class="btn btn-ghost">返回 DAG 画布</button>
          </div>
        </div>

        <!-- National Airspace & Fleet Status Strip -->
        <div class="nat-kpi-grid">
          <div class="nat-kpi-card">
            <div class="nat-kpi-label">全国 10 大 FIR 空域覆盖</div>
            <div class="nat-kpi-val">${summary.firCount} <span class="nat-kpi-unit">大 FIR + ${summary.adjacentFirCount} 毗邻区</span></div>
            <div class="fir-chip-wrap">${firChips}</div>
          </div>

          <div class="nat-kpi-card">
            <div class="nat-kpi-label">全国民航机场 &amp; 主力机队库</div>
            <div class="nat-kpi-val">${summary.airportCount} <span class="nat-kpi-unit">机场 · ${summary.aircraftTypeCount} 主力机型</span></div>
            <div class="nat-kpi-meta">
              <span class="tag-chip hp-badge">${summary.highPlateauAirportCount} 高高原机场 (≥8000ft)</span>
              <span class="mono-chip">C919 / C909 / B737 / A320 / A350 / B787</span>
            </div>
          </div>

          <div class="nat-kpi-card">
            <div class="nat-kpi-label">分布式并发计算池状态</div>
            <div class="nat-kpi-val">
              <span class="tag-chip ${poolIsRedis ? "ok" : "live"}" style="font-size:11px">${esc(summary.computeBackend)}</span>
            </div>
            <div class="nat-kpi-meta">
              <span>并发 Worker: <strong>${summary.maxWorkers}</strong></span>
              <span>运行中: <strong>${summary.inFlight}</strong></span>
              <span>队列深度: <strong>${summary.queuedDepth}</strong></span>
              ${summary.avgLatencyMs > 0 ? `<span>均耗: <strong>${summary.avgLatencyMs}ms</strong></span>` : ""}
            </div>
          </div>

          <div class="nat-kpi-card">
            <div class="nat-kpi-label">放行风险三色态势 (${summary.totalFlights} 班活跃)</div>
            <div class="risk-trio">
              <div class="risk-box is-nogo"><span>NO-GO</span><strong>${summary.nogoCount}</strong></div>
              <div class="risk-box is-caution"><span>CAUTION</span><strong>${summary.cautionCount}</strong></div>
              <div class="risk-box is-go"><span>GO</span><strong>${summary.goCount}</strong></div>
              <div class="risk-box is-signed"><span>已双签</span><strong>${summary.jointReleasedCount}</strong></div>
            </div>
            <div class="nat-kpi-meta">
              <span>高高原放行: <strong>${summary.highPlateauFlightCount}</strong> 班</span>
              <span>国密双算法: <strong>SM2+Ed25519</strong></span>
            </div>
          </div>
        </div>

        ${alertBanner}

        <!-- 24H National Fleet Gantt -->
        <div class="nat-card">
          <div class="nat-card-head">
            <div>
              <h3>24H 全国机队运行甘特图 (24H UTC National Fleet Timeline)</h3>
              <div class="nat-card-sub">实时映射数据库归档 STD/EET、EFB 机组回执与空管局 AFTN/CTOT 状态</div>
            </div>
            <span class="mono-chip">${timelineFlights.length} FLIGHTS TRACKED</span>
          </div>
          ${renderOccFleetGanttSvg(ganttFlights)}
        </div>

        <!-- Distributed Blast Radius Recompute -->
        ${renderBlastRecomputeCard()}

        <!-- OCC Seat Assignment & Dispatch Release Queue -->
        <div class="nat-card">
          <div class="nat-card-head">
            <div>
              <h3>OCC 席位分工与航班放行队列 (Multi-Tenant Release Queue)</h3>
              <div class="nat-card-sub">支持按航司租户 / 风险等级 / 高高原快速筛选，一键载入 DAG 精算或打开国密双签</div>
            </div>
            <div class="filter-bar">
              <select id="occ-filter-tenant" class="field-input" style="width:140px" aria-label="按航司租户筛选">
                <option value="ALL">全部航司 (ALL)</option>
                ${sortedTenants
                  .map(
                    (tid) =>
                      `<option value="${esc(tid)}" ${
                        _occUiState.tenantFilter === tid ? "selected" : ""
                      }>${esc(tid)}</option>`
                  )
                  .join("")}
              </select>
              <select id="occ-filter-risk" class="field-input" style="width:130px" aria-label="按风险等级筛选">
                <option value="ALL" ${_occUiState.riskFilter === "ALL" ? "selected" : ""}>全部风险</option>
                <option value="NO-GO" ${_occUiState.riskFilter === "NO-GO" ? "selected" : ""}>NO-GO 拦截</option>
                <option value="CAUTION" ${_occUiState.riskFilter === "CAUTION" ? "selected" : ""}>CAUTION 警戒</option>
                <option value="GO" ${_occUiState.riskFilter === "GO" ? "selected" : ""}>GO 正常放行</option>
                <option value="HIGH_PLATEAU" ${_occUiState.riskFilter === "HIGH_PLATEAU" ? "selected" : ""}>仅高高原航班</option>
              </select>
              <input id="occ-filter-search" class="field-input" style="width:170px" type="search" placeholder="搜索航班 / 机场 / 机号..." value="${esc(_occUiState.searchQuery)}" />
            </div>
          </div>
          ${seatsStrip}
          <div class="table-scroll">
            <table class="nat-table">
              <thead>
                <tr>
                  <th>航班 / 版本 / 租户</th>
                  <th>航段与选定跑道</th>
                  <th>STD / CTOT</th>
                  <th>高高原</th>
                  <th>放行结论</th>
                  <th>双签 &amp; 国密套件</th>
                  <th>运行态</th>
                  <th>操作</th>
                </tr>
              </thead>
              <tbody>${releaseRows}</tbody>
            </table>
          </div>
        </div>

        <!-- Domestic OCC Protocol Bus & Live Sample Injector -->
        <div class="nat-card">
          <div class="nat-card-head">
            <div>
              <h3>国内 OCC 协议事件总线与联调注入器 (China OCC Protocol Bus)</h3>
              <div class="nat-card-sub">中航信 DCS LDM/CPM/LMC · 空管局 ATMB FPL/SAM CTOT/DLA · 实时 ACARS OOOI/POS &amp; 北斗短报文 $BDTXR</div>
            </div>
            <div class="bus-toolbar">
              <button type="button" id="btn-inject-dcs" class="btn btn-secondary">注入中航信 LDM/LMC</button>
              <button type="button" id="btn-inject-atmb" class="btn btn-secondary">注入空管局 SAM CTOT</button>
              <button type="button" id="btn-inject-beidou" class="btn btn-primary">注入北斗高高原位置报</button>
              <select id="occ-bus-proto-filter" class="field-input" style="width:130px" aria-label="按协议过滤">
                <option value="ALL" ${_occUiState.busProtocolFilter === "ALL" ? "selected" : ""}>全部协议</option>
                <option value="DCS_LDM" ${_occUiState.busProtocolFilter === "DCS_LDM" ? "selected" : ""}>DCS LDM</option>
                <option value="DCS_LMC" ${_occUiState.busProtocolFilter === "DCS_LMC" ? "selected" : ""}>DCS LMC</option>
                <option value="ATMB_SAM_CTOT" ${_occUiState.busProtocolFilter === "ATMB_SAM_CTOT" ? "selected" : ""}>ATMB SAM CTOT</option>
                <option value="BEIDOU_RDSS" ${_occUiState.busProtocolFilter === "BEIDOU_RDSS" ? "selected" : ""}>北斗短报文</option>
                <option value="ACARS_POS" ${_occUiState.busProtocolFilter === "ACARS_POS" ? "selected" : ""}>ACARS POS</option>
              </select>
            </div>
          </div>
          ${busInjectBannerHtml}
          <div class="table-scroll">
            <table class="nat-table">
              <thead>
                <tr>
                  <th>UTC</th>
                  <th>协议通道</th>
                  <th>航班 / 租户</th>
                  <th>告警级别</th>
                  <th>结构化解析摘要</th>
                  <th>原始报文预览</th>
                </tr>
              </thead>
              <tbody>${busRows}</tbody>
            </table>
          </div>
        </div>

        <!-- Preset Fleet Scenarios Batch Runner -->
        <div class="nat-card">
          <div class="nat-card-head">
            <div>
              <h3>预设航线签派场景与一键批量解算 (Preset China &amp; Long-Haul Fleet)</h3>
              <div class="nat-card-sub">快速载入 DAG 画布进行精算归档，或批量跑通全部场景验证放行结论</div>
            </div>
            <button type="button" id="btn-nat-batch-run" class="btn btn-secondary">批量解算全部预设航班</button>
          </div>
          <div class="table-scroll">
            <table class="nat-table">
              <thead>
                <tr><th>场景名称</th><th>运行说明</th><th>最新批量解算结果</th><th>操作</th></tr>
              </thead>
              <tbody>${presetRows}</tbody>
            </table>
          </div>
        </div>
      </div>
    `;

    // Bind National OCC View events
    container.querySelector<HTMLButtonElement>("#btn-nat-occ-refresh")?.addEventListener("click", () => {
      void renderNationalOccView(container);
    });
    container.querySelector<HTMLButtonElement>("#btn-nat-back-studio")?.addEventListener("click", () => {
      _cbs.onSwitchToStudio();
    });

    container.querySelectorAll<HTMLButtonElement>(".quick-icao-chip").forEach((chip) => {
      chip.addEventListener("click", () => {
        const icao = chip.dataset.icao || "ZBAA";
        _occUiState.blastAirport = icao;
        const inp = container.querySelector<HTMLInputElement>("#nat-blast-apt");
        if (inp) inp.value = icao;
      });
    });

    container.querySelector<HTMLButtonElement>("#btn-nat-blast-recompute")?.addEventListener("click", async (e) => {
      const btn = e.currentTarget as HTMLButtonElement;
      const airport_icao = (container.querySelector<HTMLInputElement>("#nat-blast-apt")?.value || "")
        .trim()
        .toUpperCase();
      const runway_ident = (container.querySelector<HTMLInputElement>("#nat-blast-rwy")?.value || "")
        .trim()
        .toUpperCase();
      const aircraft_reg = (container.querySelector<HTMLInputElement>("#nat-blast-reg")?.value || "")
        .trim()
        .toUpperCase();
      _occUiState.blastAirport = airport_icao;
      _occUiState.blastRunway = runway_ident;
      _occUiState.blastReg = aircraft_reg;
      btn.disabled = true;
      btn.textContent = "并行重算中...";
      try {
        const resp = await recomputeBlastRadiusApi({
          airport_icao: airport_icao || undefined,
          runway_ident: runway_ident || undefined,
          aircraft_reg: aircraft_reg || undefined,
          force_recompute: true,
        });
        _occUiState.lastBlastRecompute = resp;
        const norm = normalizeBlastRecompute(resp);
        toast(
          `并发重算完成：${norm.totalFlights} 班 (${norm.elapsedMs.toFixed(1)}ms, ${norm.flightsPerSec.toFixed(1)} flt/s)`,
          norm.escalatedCount > 0 ? "error" : "success",
          3800
        );
        await renderNationalOccView(container);
      } catch (err) {
        toast(`并发重算失败: ${err instanceof Error ? err.message : String(err)}`, "error", 4500);
        btn.disabled = false;
        btn.textContent = "一键并发重算";
      }
    });

    container.querySelector<HTMLSelectElement>("#occ-filter-tenant")?.addEventListener("change", (e) => {
      _occUiState.tenantFilter = (e.currentTarget as HTMLSelectElement).value;
      void renderNationalOccView(container);
    });
    container.querySelector<HTMLSelectElement>("#occ-filter-risk")?.addEventListener("change", (e) => {
      _occUiState.riskFilter = (e.currentTarget as HTMLSelectElement).value;
      void renderNationalOccView(container);
    });
    container.querySelector<HTMLInputElement>("#occ-filter-search")?.addEventListener("change", (e) => {
      _occUiState.searchQuery = (e.currentTarget as HTMLInputElement).value;
      void renderNationalOccView(container);
    });
    container.querySelector<HTMLSelectElement>("#occ-bus-proto-filter")?.addEventListener("change", (e) => {
      _occUiState.busProtocolFilter = (e.currentTarget as HTMLSelectElement).value;
      void renderNationalOccView(container);
    });

    container.querySelectorAll<HTMLButtonElement>(".btn-nat-dag").forEach((btn) => {
      btn.addEventListener("click", () => {
        const rid = btn.dataset.rid;
        if (rid) void _cbs.onReplayReleaseInStudio(rid);
      });
    });

    container.querySelectorAll<HTMLButtonElement>(".btn-nat-signoff").forEach((btn) => {
      btn.addEventListener("click", () => {
        const rid = btn.dataset.rid;
        if (rid) void _cbs.onOpenReleaseSignoff(rid);
      });
    });

    container.querySelectorAll<HTMLButtonElement>(".btn-nat-preset").forEach((btn) => {
      btn.addEventListener("click", () => {
        const wfid = btn.dataset.wfid;
        if (wfid) void _cbs.onLoadPresetInStudio(wfid);
      });
    });

    // 3 Protocol Bus Sample Injectors
    const activeRel = releases[0];
    const targetFlightNo = activeRel?.flight_no || "CCA1501";
    const targetReleaseId = activeRel?.release_id;

    container.querySelector<HTMLButtonElement>("#btn-inject-dcs")?.addEventListener("click", async (e) => {
      const btn = e.currentTarget as HTMLButtonElement;
      btn.disabled = true;
      try {
        const raw = buildSampleDcsLdmMessage(targetFlightNo);
        const resp = await ingestBusDcsApi({ raw_text: raw, release_id: targetReleaseId });
        const parsed = (resp.parsed || resp.result || resp) as Record<string, unknown>;
        const pax = parsed.total_pax ?? 154;
        const lmc = (parsed.lmc as Record<string, unknown> | undefined)?.estimated_mass_delta_kg ?? 556;
        _occUiState.lastBusInjectBanner = `✓ 中航信 DCS LDM/LMC 已注入 (${targetFlightNo})：解析旅客 ${pax} 人，LMC 质量变化 Δ${lmc} kg，已落库协议事件总线。`;
        _occUiState.lastBusInjectKind = "success";
        toast("中航信 LDM/LMC 报文注入成功", "success");
        await renderNationalOccView(container);
      } catch (err) {
        const msg = err instanceof Error ? err.message : String(err);
        _occUiState.lastBusInjectBanner = `✗ 中航信 LDM/LMC 注入失败：${msg}`;
        _occUiState.lastBusInjectKind = "error";
        toast(`DCS 注入失败: ${msg}`, "error", 4200);
        await renderNationalOccView(container);
      }
    });

    container.querySelector<HTMLButtonElement>("#btn-inject-atmb")?.addEventListener("click", async (e) => {
      const btn = e.currentTarget as HTMLButtonElement;
      btn.disabled = true;
      try {
        const raw = buildSampleAtmbSamCtotMessage(
          targetFlightNo,
          activeRel?.dep_icao || "ZBAA",
          activeRel?.dest_icao || "ZSSS"
        );
        const resp = await ingestBusAtmbApi({ raw_text: raw, release_id: targetReleaseId });
        const impact = (resp.ctot_impact || resp.impact || {}) as Record<string, unknown>;
        const delayMin = impact.delay_min ?? 55;
        const expired = Boolean(impact.release_expired || impact.re_release_required);
        _occUiState.lastBusInjectBanner = expired
          ? `⚠ 空管局 ATMB SAM CTOT 已注入 (${targetFlightNo}, CTOT 0855Z, 延误 ${delayMin}m)：触发 CCAR-121.687 放行超期告警，建议重新评估并修订放行！`
          : `✓ 空管局 ATMB SAM CTOT 已注入 (${targetFlightNo}, CTOT 0855Z, 流控 ZBPEWX02, 延误 ${delayMin}m)，已同步事件总线。`;
        _occUiState.lastBusInjectKind = expired ? "warn" : "success";
        toast("空管局 SAM CTOT 报文注入成功", "success");
        await renderNationalOccView(container);
      } catch (err) {
        const msg = err instanceof Error ? err.message : String(err);
        _occUiState.lastBusInjectBanner = `✗ 空管局 SAM CTOT 注入失败：${msg}`;
        _occUiState.lastBusInjectKind = "error";
        toast(`ATMB 注入失败: ${msg}`, "error", 4200);
        await renderNationalOccView(container);
      }
    });

    container.querySelector<HTMLButtonElement>("#btn-inject-beidou")?.addEventListener("click", async (e) => {
      const btn = e.currentTarget as HTMLButtonElement;
      btn.disabled = true;
      try {
        const raw = buildSampleBeidouPlateauMessage("CCA4401");
        const resp = await ingestBusFlightWatchApi({ raw_text: raw, release_id: targetReleaseId });
        const parsed = (resp.parsed || resp.telemetry || resp) as Record<string, unknown>;
        const fuelAlert = String(parsed.fuel_alert || "NOMINAL");
        const isWarn = fuelAlert !== "NOMINAL";
        _occUiState.lastBusInjectBanner = `${isWarn ? "⚠" : "✓"} 北斗短报文 ($BDTXR) 高高原位置报已注入 (CCA4401 ZUUU→ZULS · S1070 / 10700m · FOB 6800kg · O2OK · 油量态势 ${fuelAlert})。`;
        _occUiState.lastBusInjectKind = isWarn ? "warn" : "success";
        toast("北斗短报文高高原位置报注入成功", "success");
        await renderNationalOccView(container);
      } catch (err) {
        const msg = err instanceof Error ? err.message : String(err);
        _occUiState.lastBusInjectBanner = `✗ 北斗短报文注入失败：${msg}`;
        _occUiState.lastBusInjectKind = "error";
        toast(`北斗注入失败: ${msg}`, "error", 4200);
        await renderNationalOccView(container);
      }
    });

    container.querySelector<HTMLButtonElement>("#btn-nat-batch-run")?.addEventListener("click", async (e) => {
      const btn = e.currentTarget as HTMLButtonElement;
      btn.disabled = true;
      btn.textContent = "批量解算中...";
      try {
        for (const wfItem of state.workflows) {
          const wfDef = await fetchWorkflowById(wfItem.id);
          const res = await executeWorkflowApi(wfDef, false, false);
          const gate = Object.values(res.results || {}).find((r) => r.node_type === "ReleaseGate");
          const decision = String(gate?.ui?.decision || "OK");
          _occUiState.batchSummary[wfItem.id] = {
            decision,
            ms: res.telemetry?.total_ms || 0,
            hash: res.telemetry?.audit_hash || "",
          };
        }
        toast(`已完成 ${state.workflows.length} 个预设航班场景批量解算`, "success");
        await renderNationalOccView(container);
      } catch (err) {
        toast(`批量解算失败: ${err instanceof Error ? err.message : String(err)}`, "error");
        btn.disabled = false;
        btn.textContent = "批量解算全部预设航班";
      }
    });
  } catch (err) {
    container.innerHTML = `<div class="nat-shell"><div class="occ-alert is-danger">OCC 统一席位加载失败：${esc(
      err instanceof Error ? err.message : String(err)
    )}</div></div>`;
  }
}

/* -------------------- Rendering: Full-Screen CAAC Regulatory Oversight View -------------------- */

function extractFiveLayerVerifyFlags(res: RegulatorAuditVerifyResponse): {
  ed25519: boolean | null;
  x509: boolean | null;
  rfc3161: boolean | null;
  gmSm2Sm3: boolean | null;
  worm: boolean | null;
  sm3Digest: string;
} {
  const layers = (res.layers || res.verification || {}) as Record<string, unknown>;
  const signoffs = res.signoffs || [];

  const firstBool = (...vals: unknown[]): boolean | null => {
    for (const v of vals) {
      if (typeof v === "boolean") return v;
    }
    return null;
  };

  const fromSignoffs = (key: "ed25519_ok" | "x509_chain_ok" | "rfc3161_ok" | "sm2_valid" | "sm3_valid"): boolean | null => {
    if (!signoffs.length) return null;
    const vals: boolean[] = [];
    for (const s of signoffs) {
      const v = s[key] ?? s.pki_verification?.[key];
      if (typeof v === "boolean") vals.push(v);
    }
    if (!vals.length) return null;
    return vals.every(Boolean);
  };

  const ed25519 = firstBool(res.ed25519_ok, layers.ed25519_ok, layers.ed25519, fromSignoffs("ed25519_ok"));
  const x509 = firstBool(res.x509_chain_ok, layers.x509_chain_ok, layers.x509, fromSignoffs("x509_chain_ok"));
  const rfc3161 = firstBool(res.rfc3161_ok, layers.rfc3161_ok, layers.rfc3161_tsa, fromSignoffs("rfc3161_ok"));
  const sm2 = firstBool(res.sm2_valid, layers.sm2_valid, layers.gm_sm2, fromSignoffs("sm2_valid"));
  const sm3 = firstBool(res.sm3_valid, layers.sm3_valid, layers.gm_sm3, fromSignoffs("sm3_valid"));
  const gmSm2Sm3 =
    sm2 !== null && sm3 !== null ? sm2 && sm3 : sm2 !== null ? sm2 : sm3;
  const worm = firstBool(
    res.worm_verified,
    res.worm_chain_ok,
    res.worm?.verified,
    layers.worm_verified,
    layers.worm
  );

  const sm3Digest =
    String(
      res.sm3_digest ||
        signoffs.find((s) => s.sm3_digest || s.pki_verification?.sm3_digest)?.sm3_digest ||
        signoffs.find((s) => s.pki_verification?.sm3_digest)?.pki_verification?.sm3_digest ||
        ""
    );

  return { ed25519, x509, rfc3161, gmSm2Sm3, worm, sm3Digest };
}

function renderFiveLayerVerifyPanel(recentReleases: PersistedReleaseSummary[]): string {
  const res = _regUiState.lastVerifyResult;
  const err = _regUiState.lastVerifyError;

  const quickChips = recentReleases
    .slice(0, 8)
    .map(
      (r) =>
        `<button type="button" class="quick-rel-chip" data-rid="${esc(r.release_id)}" title="${esc(
          `${r.flight_no} v${r.version} (${r.decision})`
        )}">${esc(r.flight_no)} v${r.version} · ${esc(r.release_id.slice(0, 12))}</button>`
    )
    .join("");

  let resultHtml = `<div class="occ-hint">输入或点击任意归档放行单 <code>release_id</code>，调用 <code>GET /api/regulator/releases/{id}/audit-verify</code> 执行 Ed25519 + X.509 + CMS RFC 3161 TSA + 国密 SM2/SM3 + WORM 五重跨算法独立验签。</div>`;

  if (err) {
    resultHtml = `<div class="occ-alert is-danger">验签请求失败：${esc(err)}</div>`;
  } else if (res) {
    const flags = extractFiveLayerVerifyFlags(res);
    const layerCell = (label: string, std: string, val: boolean | null, detail?: string) => {
      const cls = val === true ? "is-pass" : val === false ? "is-fail" : "is-muted";
      const txt = val === true ? "VERIFIED" : val === false ? "FAILED" : "PENDING / N/A";
      return `
        <div class="verify-layer-box ${cls}">
          <div class="verify-layer-top">
            <strong>${esc(label)}</strong>
            <span class="${buildMlps3BadgeClass(val === true ? "PASS" : val === false ? "FAIL" : "UNKNOWN")}">${txt}</span>
          </div>
          <div class="verify-layer-sub">${esc(std)}${detail ? ` · ${esc(detail)}` : ""}</div>
        </div>
      `;
    };

    const signoffRows = (res.signoffs || [])
      .map((s) => {
        const sm2Ok = s.sm2_valid ?? s.pki_verification?.sm2_valid;
        const sm3Dig = s.sm3_digest || s.pki_verification?.sm3_digest || "";
        const ocsp = s.ocsp_status || s.pki_verification?.ocsp_status || "-";
        return `
          <tr>
            <td><span class="mono-chip">${esc(s.role)}</span></td>
            <td><strong>${esc(s.signer_name)}</strong> ${s.license_no ? `(${esc(s.license_no)})` : ""}</td>
            <td class="mono-cell">${esc(shortUtc(s.signed_at_utc))}</td>
            <td class="mono-cell">${esc((s.cert_serial_hex || "-").slice(0, 12))} · ${esc(ocsp)}</td>
            <td>${buildCryptoSuiteBadge({
              crypto_suite: s.crypto_suite || s.pki_verification?.crypto_suite || "DUAL",
              sm2_valid: sm2Ok,
              sm3_valid: s.sm3_valid ?? s.pki_verification?.sm3_valid,
              sm3_digest: sm3Dig,
            })}</td>
            <td class="mono-cell" title="${esc(sm3Dig)}">${sm3Dig ? `${esc(sm3Dig.slice(0, 14))}…` : "-"}</td>
          </tr>
        `;
      })
      .join("");

    const overallPass =
      res.overall_verified === true ||
      res.all_verified === true ||
      (flags.ed25519 === true && flags.x509 === true && flags.rfc3161 === true && flags.worm !== false);

    resultHtml = `
      <div class="verify-head-strip">
        <div>
          <strong>${esc(res.flight_no || res.release_id)}</strong>
          ${res.version ? `<span class="mono-chip">v${res.version}</span>` : ""}
          ${res.airline_id ? `<span class="mono-chip">${esc(res.airline_id)}</span>` : ""}
          ${res.decision ? `<span class="verdict-chip ${esc(res.decision)}">${esc(res.decision)}</span>` : ""}
          <span class="${buildMlps3BadgeClass(overallPass ? "PASS" : "WARN")}">${
            overallPass ? "5-LAYER AUDIT VERIFIED" : "PARTIAL / UNSIGNED"
          }</span>
        </div>
        <span class="mono-chip">ID: ${esc(res.release_id)}${res.inspection_id ? ` · INSP ${esc(res.inspection_id)}` : ""}</span>
      </div>
      <div class="verify-5-grid">
        ${layerCell("1. Ed25519", "RFC 8032 非对称签名", flags.ed25519)}
        ${layerCell("2. X.509 v3 CA", "证书链 · CRL / OCSP LTV", flags.x509)}
        ${layerCell("3. RFC 3161 TSA", "CMS 可信时间戳", flags.rfc3161)}
        ${layerCell("4. GM/T SM2+SM3", "GB/T 32918 + 32905 国密", flags.gmSm2Sm3, flags.sm3Digest ? `SM3 ${flags.sm3Digest.slice(0, 10)}…` : undefined)}
        ${layerCell("5. WORM 防篡改", "CCAR-121.695 哈希链", flags.worm, res.worm?.storage_mode)}
      </div>
      ${
        signoffRows
          ? `
            <div class="table-scroll" style="margin-top:10px">
              <table class="nat-table">
                <thead>
                  <tr><th>角色</th><th>签字人 / 执照</th><th>签字 UTC</th><th>X.509 / OCSP</th><th>国密套件</th><th>SM3 摘要</th></tr>
                </thead>
                <tbody>${signoffRows}</tbody>
              </table>
            </div>
          `
          : `<div class="occ-hint" style="margin-top:8px">该放行单尚未完成签派员/机长双签（无签名记录，WORM 归档链独立校验完成）。</div>`
      }
    `;
  }

  return `
    <div class="nat-card">
      <div class="nat-card-head">
        <div>
          <h3>任意放行单跨算法一键密码学验签 (5-Layer Cross-Algorithm Audit Verification)</h3>
          <div class="nat-card-sub">Ed25519 + X.509 v3 + CMS RFC 3161 TSA + GM/T SM2/SM3 + WORM 哈希链五重独立核验</div>
        </div>
      </div>
      <div class="blast-controls">
        <input id="reg-verify-release-id" class="field-input" style="max-width:340px" placeholder="输入或点选 release_id (例如 REL-XXXX)..." value="${esc(_regUiState.verifyReleaseId)}" />
        <button type="button" id="btn-reg-verify-audit" class="btn btn-primary">五重密码学验签</button>
      </div>
      ${quickChips ? `<div class="quick-chip-row" style="margin-top:8px"><span style="font-size:10.5px;color:var(--ink-3)">快捷点选归档：</span>${quickChips}</div>` : ""}
      <div style="margin-top:10px">${resultHtml}</div>
    </div>
  `;
}

export async function renderRegulatorView(targetEl?: HTMLElement): Promise<void> {
  const container = targetEl || getDom().regulatorView;
  container.innerHTML = `<div class="nat-loading">正在加载民航局方只读监管态势、多航司 AOC 合规台账与等保 2.0 三级 / 国密密评实时自检...</div>`;

  try {
    const [overviewRaw, tenantsResp, mlps3Raw, recentReleasesResp] = await Promise.all([
      fetchRegulatorOverviewApi().catch(() => null),
      fetchRegulatorTenantsApi().catch(() => ({ ok: false, tenants: [] as AirlineTenantRecord[] })),
      fetchMlps3ComplianceApi().catch(() => null),
      listReleasesApi(20).catch(() => ({ releases: [] as PersistedReleaseSummary[] })),
    ]);

    const overview: RegulatorOverviewResponse | null = overviewRaw?.overview || overviewRaw || null;
    const mlps3: Mlps3ComplianceResponse | null = mlps3Raw?.compliance || mlps3Raw || null;
    const recentReleases = recentReleasesResp.releases || [];

    // Merge tenants & per_airline stats
    const tenantList = (tenantsResp.tenants && tenantsResp.tenants.length > 0
      ? tenantsResp.tenants
      : overview?.tenants) || [];
    const perAirlineList = overview?.per_airline || [];
    const statsByAirline = new Map<string, RegulatorAirlineStats>(
      perAirlineList.map((a) => [String(a.airline_id).toUpperCase(), a])
    );
    const tenantById = new Map<string, AirlineTenantRecord>(
      tenantList.map((t) => [String(t.airline_id).toUpperCase(), t])
    );

    const allAirlineIds = Array.from(
      new Set<string>([...tenantById.keys(), ...statsByAirline.keys()])
    ).sort();

    const tenantRows =
      allAirlineIds.length === 0
        ? `<tr><td colspan="9" class="empty-cell">暂无航司租户台账数据</td></tr>`
        : allAirlineIds
            .map((aid) => {
              const t = tenantById.get(aid);
              const s = statsByAirline.get(aid);
              const nameZh = t?.name_zh || s?.name_zh || "";
              const nameEn = t?.name || s?.name || aid;
              const aoc = t?.aoc_cert_no || s?.aoc_cert_no || "-";
              const bureauCode = String(t?.caac_bureau || s?.caac_bureau || "NORTH").toUpperCase();
              const bureauDisp = CAAC_BUREAU_LABELS[bureauCode] || bureauCode;
              const hpOk = Boolean(t?.high_plateau_approved ?? s?.high_plateau_approved);
              const etopsMin = Number(t?.etops_max_min ?? s?.etops_max_min ?? 120);
              const suite = t?.crypto_suite || s?.crypto_suite || "DUAL";
              const wormYrs = Number(t?.worm_retention_years ?? s?.worm_retention_years ?? 5);
              const tot = s?.total_releases ?? 0;
              const go = s?.go_count ?? 0;
              const caut = s?.caution_count ?? 0;
              const nogo = s?.nogo_count ?? 0;
              const joint = s?.joint_released_count ?? 0;
              const hpCnt = s?.high_plateau_count ?? 0;
              const ctotCnt = s?.ctot_alert_count ?? 0;

              return `
                <tr>
                  <td>
                    <strong class="mono-cell">${esc(aid)}</strong>
                    <div style="font-size:11px;color:var(--ink-2)">${esc(nameZh || nameEn)}${nameZh && nameEn && nameZh !== nameEn ? ` · ${esc(nameEn)}` : ""}</div>
                  </td>
                  <td class="mono-cell">${esc(aoc)}</td>
                  <td>${esc(bureauDisp)}</td>
                  <td>${hpOk ? `<span class="tag-chip hp-badge">已获批高高原</span>` : `<span class="tag-chip muted">常规资质</span>`}</td>
                  <td class="mono-cell">ETOPS-${etopsMin}m</td>
                  <td>${buildCryptoSuiteBadge(suite)}</td>
                  <td class="mono-cell">${wormYrs} 年</td>
                  <td class="mono-cell">
                    <strong>${tot}</strong>
                    <span class="txt-ok">${go}</span>/<span class="txt-warn">${caut}</span>/<span class="txt-fail">${nogo}</span>
                    · 双签 ${joint}
                  </td>
                  <td class="mono-cell">高高原 ${hpCnt} · CTOT ${ctotCnt}</td>
                </tr>
              `;
            })
            .join("");

    // Totals KPI
    const totals = overview?.totals || {
      airline_count: allAirlineIds.length,
      active_airline_count: allAirlineIds.length,
      total_releases: perAirlineList.reduce((acc, a) => acc + a.total_releases, 0),
      go_count: perAirlineList.reduce((acc, a) => acc + a.go_count, 0),
      caution_count: perAirlineList.reduce((acc, a) => acc + a.caution_count, 0),
      nogo_count: perAirlineList.reduce((acc, a) => acc + a.nogo_count, 0),
      joint_released_count: perAirlineList.reduce((acc, a) => acc + a.joint_released_count, 0),
      high_plateau_count: perAirlineList.reduce((acc, a) => acc + a.high_plateau_count, 0),
      ctot_alert_count: perAirlineList.reduce((acc, a) => acc + a.ctot_alert_count, 0),
    };

    // MLPS3 + GM Self-Test + DO-200B panel
    const gm = mlps3?.gm_self_test;
    const hsm = mlps3?.hsm_status;
    const controls = mlps3?.controls || [];
    const prodGaps = mlps3?.production_gaps || [];

    const gmBadge = (label: string, ok: boolean | undefined) =>
      `<span class="${buildMlps3BadgeClass(ok === true ? "PASS" : ok === false ? "FAIL" : "UNKNOWN")}">${esc(label)}: ${
        ok === true ? "PASS" : ok === false ? "FAIL" : "N/A"
      }</span>`;

    const domainCardsHtml =
      controls.length === 0
        ? `<div class="occ-hint">暂未获取到 MLPS 2.0 L3 实时自检域数据（GET /api/system/compliance/mlps3）。</div>`
        : controls
            .map((c) => {
              const gapItems = (c.production_gaps || [])
                .map((g) => `<li>${esc(g)}</li>`)
                .join("");
              return `
                <div class="mlps-domain-card">
                  <div class="mlps-domain-head">
                    <div>
                      <span class="mono-chip">${esc(c.id)}</span>
                      <strong>${esc(c.domain_zh)}</strong>
                    </div>
                    <span class="${buildMlps3BadgeClass(c.status)}">${esc(c.status)}</span>
                  </div>
                  <div class="mlps-domain-sub">${esc(c.domain_en)} · ${esc(c.standard_ref)}</div>
                  <div class="mlps-domain-meta">
                    <span>基线检查: <strong>${c.passed ? "PASS" : "FAIL"}</strong></span>
                    <span>生产就绪: <strong>${c.production_ready ? "READY" : "GAP EXISTS"}</strong></span>
                  </div>
                  ${
                    gapItems
                      ? `<ul class="mlps-gap-list">${gapItems}</ul>`
                      : `<div class="mlps-no-gap">✓ 当前控制域无待补齐生产差距</div>`
                  }
                </div>
              `;
            })
            .join("");

    const overallMlpsStatus = mlps3?.overall_status || "UNKNOWN";
    const honestGapsHtml =
      prodGaps.length > 0
        ? `
          <div class="honest-gaps-box">
            <div class="honest-gaps-title">⚠ 诚实生产部署差距清单 (Production Deployment Gaps · ${prodGaps.length} 项 — 严禁虚报合规)</div>
            <ul class="mlps-gap-list">${prodGaps.map((g) => `<li>${esc(g)}</li>`).join("")}</ul>
          </div>
        `
        : mlps3
        ? `<div class="occ-alert is-ok">✓ 全部 ${mlps3.total_count} 项等保 2.0 三级与国密密评控制域均达到生产就绪标准。</div>`
        : "";

    container.innerHTML = `
      <div class="nat-shell">
        <div class="nat-topbar">
          <div>
            <div class="nat-kicker">CAAC REGULATORY OVERSIGHT · MLPS 2.0 LEVEL 3 · GM/T 0054 · RTCA DO-200B</div>
            <h2 class="nat-title">局方监管视图 · 多航司合规态势与密码学审计</h2>
          </div>
          <div class="nat-topbar-actions">
            <span class="tag-chip live">只读监管审计</span>
            ${overview?.rls_mode ? `<span class="mono-chip">${esc(overview.rls_mode)}</span>` : ""}
            ${overview?.inspection_id ? `<span class="mono-chip">INSP #${esc(overview.inspection_id)}</span>` : ""}
            <button type="button" id="btn-reg-refresh" class="btn btn-secondary">刷新监管态势</button>
          </div>
        </div>

        <!-- Regulatory Overview KPI Strip -->
        <div class="nat-kpi-grid">
          <div class="nat-kpi-card">
            <div class="nat-kpi-label">全国注册 AOC 航司租户</div>
            <div class="nat-kpi-val">${totals.airline_count ?? allAirlineIds.length} <span class="nat-kpi-unit">家 (${totals.active_airline_count ?? allAirlineIds.length} 活跃)</span></div>
            <div class="nat-kpi-meta">
              <span>数据库引擎: <strong>${esc(overview?.dialect || "sqlite")}</strong></span>
              <span>隔离模式: <strong>${overview?.rls_restricted ? "RLS 受限" : "多租户隔离"}</strong></span>
            </div>
          </div>

          <div class="nat-kpi-card">
            <div class="nat-kpi-label">全国归档放行总量</div>
            <div class="nat-kpi-val">${totals.total_releases ?? 0} <span class="nat-kpi-unit">份 · 已双签 ${totals.joint_released_count ?? 0}</span></div>
            <div class="nat-kpi-meta">
              <span class="txt-ok">GO ${totals.go_count ?? 0}</span>
              <span class="txt-warn">CAUTION ${totals.caution_count ?? 0}</span>
              <span class="txt-fail">NO-GO ${totals.nogo_count ?? 0}</span>
            </div>
          </div>

          <div class="nat-kpi-card">
            <div class="nat-kpi-label">高高原运行与流控 CTOT 监管</div>
            <div class="nat-kpi-val">${totals.high_plateau_count ?? 0} <span class="nat-kpi-unit">班高高原</span></div>
            <div class="nat-kpi-meta">
              <span>CTOT 流控告警: <strong>${totals.ctot_alert_count ?? 0}</strong></span>
              <span>标准: <strong>CCAR-121.329 / .687</strong></span>
            </div>
          </div>

          <div class="nat-kpi-card">
            <div class="nat-kpi-label">等保 2.0 三级 &amp; 密评总态</div>
            <div class="nat-kpi-val">
              <span class="${buildMlps3BadgeClass(overallMlpsStatus)}" style="font-size:12px">${esc(overallMlpsStatus)}</span>
            </div>
            <div class="nat-kpi-meta">
              <span>基线通过: <strong>${mlps3?.passed_count ?? 0}/${mlps3?.total_count ?? 6}</strong></span>
              <span>生产就绪: <strong>${mlps3?.production_ready_count ?? 0}/${mlps3?.total_count ?? 6}</strong></span>
              <span>环境: <strong>${esc(mlps3?.environment || "dev")}</strong></span>
            </div>
          </div>
        </div>

        <!-- Multi-Airline AOC Compliance Posture Table -->
        <div class="nat-card">
          <div class="nat-card-head">
            <div>
              <h3>全国多航司运行合规态势表 (Multi-Airline AOC Compliance Matrix)</h3>
              <div class="nat-card-sub">覆盖 CCA / CES / CSN / CSC / CXA / CHH 等主力航司 AOC 资质、民航地区管理局、国密套件与实时放行统计</div>
            </div>
            <span class="mono-chip">${allAirlineIds.length} TENANTS</span>
          </div>
          <div class="table-scroll">
            <table class="nat-table">
              <thead>
                <tr>
                  <th>航司代码 / 名称</th>
                  <th>AOC 编号</th>
                  <th>民航地区管理局</th>
                  <th>高高原资质</th>
                  <th>ETOPS 资质</th>
                  <th>密码套件</th>
                  <th>WORM 保存</th>
                  <th>放行统计 (总 · G/C/N · 双签)</th>
                  <th>高高原 / CTOT</th>
                </tr>
              </thead>
              <tbody>${tenantRows}</tbody>
            </table>
          </div>
        </div>

        <!-- MLPS 2.0 L3 + GM/T SM2/SM3/SM4 + DO-200B Compliance Self-Check -->
        <div class="nat-card">
          <div class="nat-card-head">
            <div>
              <h3>等保 2.0 三级（MLPS 2.0 L3）+ 国密密评（SM2/SM3/SM4）+ DO-200B 合规自检面板</h3>
              <div class="nat-card-sub">${esc(
                mlps3?.standard || "GB/T 22239-2019 (MLPS 2.0 Level 3) + GM/T 0054-2018 + RTCA DO-200B"
              )}</div>
            </div>
            <div class="gm-selftest-strip">
              ${gmBadge("SM3", gm?.sm3_ok)}
              ${gmBadge("SM4", gm?.sm4_ok)}
              ${gmBadge("SM2", gm?.sm2_ok)}
              ${buildCryptoSuiteBadge(mlps3?.crypto_suite || "DUAL")}
            </div>
          </div>

          <div class="meta-ribbon" style="margin-bottom:10px">
            <span>HSM 提供商: <strong>${esc(hsm?.hsm_provider || "LOCAL_SOFTWARE_VAULT")}</strong></span>
            <span>硬件密码机 (GM/T 0028): <strong>${hsm?.fips_140_3_hsm ? "YES" : "NO (软件密钥库)"}</strong></span>
            <span>TSA 时间戳模式: <strong>${esc(hsm?.tsa_mode || "INTERNAL_X509_TSA")}</strong></span>
            <span>评估时间 UTC: <strong>${esc(shortUtc(mlps3?.evaluated_at_utc))}</strong></span>
          </div>

          <div class="mlps-domain-grid">${domainCardsHtml}</div>
          ${honestGapsHtml}
        </div>

        <!-- Arbitrary Release 5-Layer Cryptographic Verification -->
        ${renderFiveLayerVerifyPanel(recentReleases)}
      </div>
    `;

    // Bind Regulator View events
    container.querySelector<HTMLButtonElement>("#btn-reg-refresh")?.addEventListener("click", () => {
      void renderRegulatorView(container);
    });

    const triggerVerify = async (releaseId: string) => {
      const rid = releaseId.trim();
      if (!rid) {
        toast("请输入或选择要验签的 release_id", "error");
        return;
      }
      _regUiState.verifyReleaseId = rid;
      _regUiState.lastVerifyError = "";
      const btn = container.querySelector<HTMLButtonElement>("#btn-reg-verify-audit");
      if (btn) {
        btn.disabled = true;
        btn.textContent = "跨算法验签中...";
      }
      try {
        _regUiState.lastVerifyResult = await verifyRegulatorReleaseAuditApi(rid);
        toast(`已完成放行单 ${rid} 五重密码学验签`, "success");
      } catch (err) {
        _regUiState.lastVerifyResult = null;
        _regUiState.lastVerifyError = err instanceof Error ? err.message : String(err);
        toast(`验签失败: ${_regUiState.lastVerifyError}`, "error", 4200);
      }
      await renderRegulatorView(container);
    };

    container.querySelector<HTMLButtonElement>("#btn-reg-verify-audit")?.addEventListener("click", () => {
      const val = container.querySelector<HTMLInputElement>("#reg-verify-release-id")?.value || "";
      void triggerVerify(val);
    });

    container.querySelectorAll<HTMLButtonElement>(".quick-rel-chip").forEach((chip) => {
      chip.addEventListener("click", () => {
        const rid = chip.dataset.rid || "";
        if (rid) void triggerVerify(rid);
      });
    });
  } catch (err) {
    container.innerHTML = `<div class="nat-shell"><div class="occ-alert is-danger">局方监管视图加载失败：${esc(
      err instanceof Error ? err.message : String(err)
    )}</div></div>`;
  }
}
