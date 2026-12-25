/* ==========================================================================
   AeroFlow Dispatch Studio — OFP Drawer, Vertical Profile & Provenance Ledger
   ========================================================================== */

import {
  fetchResilienceStatus,
  saveReleaseApi,
  syncAirportsApi,
  syncNavaidsApi,
} from "./api";
import { buildVerticalProfileSvg } from "./instruments";
import { esc, findOfpResult, getDom, shortUtc, state, toast } from "./state";
import type { OFPReleaseUI, ProviderResilienceTelemetry } from "./types";

export interface OfpModalCallbacks {
  onReloadAndRecompute: () => Promise<void>;
  onOpenReleasesWithId: (releaseId: string) => void;
}

let _cb: OfpModalCallbacks = {
  onReloadAndRecompute: async () => {},
  onOpenReleasesWithId: () => {},
};

export function initOfpModalCallbacks(cb: OfpModalCallbacks): void {
  _cb = cb;
}

export function openOfpModal(nodeId: string | null = null): void {
  const res = findOfpResult(nodeId);
  if (!res?.ui) {
    toast("请先执行包含 OFP 放行单编译节点的工作流", "error");
    return;
  }
  state.activeOfpNodeId = res.node_id;
  renderOfpModalContent(res.ui as unknown as OFPReleaseUI);
  getDom().ofpBackdrop.hidden = false;
}

export async function archiveCurrentRelease(): Promise<void> {
  const res = findOfpResult(state.activeOfpNodeId);
  if (!res?.ui) {
    toast("当前无可归档的 OFP 放行单", "error");
    return;
  }
  const ofp = res.ui as unknown as OFPReleaseUI;
  const auditHash = ofp.audit_hash || state.telemetry?.audit_hash || "UNEXECUTED";
  const btn = getDom().btnSaveRelease;
  btn.disabled = true;
  const origText = btn.textContent || "归档放行单";
  btn.textContent = "归档中...";
  try {
    const resp = await saveReleaseApi({
      workflow: state.workflow,
      ofp_release: ofp,
      provenance_ledger: ofp.provenance_ledger || state.provenanceLedger,
      audit_hash: auditHash,
      reference_utc: ofp.reference_utc || state.referenceUtc,
    });
    const rel = resp.release;
    toast(`已归档 ${rel.flight_no} v${rel.version} (#${rel.audit_hash.slice(0, 8)})`, "success", 3600);
    getDom().ofpBackdrop.hidden = true;
    _cb.onOpenReleasesWithId(rel.release_id);
  } catch (err) {
    toast(err instanceof Error ? err.message : String(err), "error", 4500);
  } finally {
    btn.disabled = false;
    btn.textContent = origText;
  }
}

export function renderOfpModalContent(ofp: OFPReleaseUI): void {
  const dom = getDom();
  dom.ofpModalBadge.className = `verdict-chip ${ofp.decision}`;
  dom.ofpModalBadge.textContent = ofp.decision;
  const altnLabel = ofp.altn2_icao ? `${ofp.altn_icao}/${ofp.altn2_icao}` : ofp.altn_icao;
  dom.ofpModalTitle.textContent = `${ofp.flight_no} · ${ofp.dep_icao} -> ${ofp.dest_icao} (ALTN ${altnLabel}) · ${ofp.aircraft_code}`;

  if (state.ofpViewMode === "raw") {
    dom.ofpModalBody.innerHTML = `<pre class="ofp-raw-pre">${esc(ofp.ofp_text)}</pre>`;
    return;
  }

  if (state.ofpViewMode === "provenance") {
    renderProvenanceView(ofp);
    return;
  }

  const eh = Math.floor(ofp.eet_min / 60);
  const em = ofp.eet_min % 60;
  const navRows = (ofp.navlog || [])
    .map((lg) => {
      const ch = Math.floor(lg.cum_min / 60);
      const cm = lg.cum_min % 60;
      const moraFl = lg.mora_ft ? `${Math.round(lg.mora_ft / 100)}` : "-";
      return `
        <tr>
          <td><strong>${esc(lg.fix)}</strong></td>
          <td>${esc(lg.airway)}</td>
          <td>FL${String(lg.fl).padStart(3, "0")}</td>
          <td>${String(lg.trk).padStart(3, "0")}°</td>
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
    })
    .join("");

  const auditCards = (ofp.checks || [])
    .map(
      (c) => `
      <div class="audit-item ${esc(c.status)}">
        <div style="display:flex;justify-content:space-between;font-family:var(--mono);font-size:10.5px;font-weight:700">
          <span>${esc(c.code)} · ${esc(c.title)}</span><span>${esc(c.status)}</span>
        </div>
        <div style="font-size:11px;color:var(--ink-2);margin-top:3px">${esc(c.detail)}</div>
      </div>
    `
    )
    .join("");

  const stepStr = ofp.step_climb?.step_climb_recommended
    ? `FL${ofp.effective_fl}→FL${ofp.step_climb.step_fl}`
    : `FL${ofp.effective_fl} / M${ofp.cruise_mach.toFixed(2)}`;
  const saveTotal =
    Number(ofp.step_climb?.est_fuel_saved_kg || 0) + Number(ofp.redispatch_saved_kg || 0);

  dom.ofpModalBody.innerHTML = `
    <div class="meta-ribbon">
      <span>REF UTC: <strong>${esc(ofp.reference_utc || ofp.generated_utc || "-")}</strong></span>
      <span>ROUTE: <strong>${esc(ofp.airway_spec || "DCT")}</strong></span>
      <span>FUEL ALTN: <strong>${esc(ofp.governing_altn_icao || ofp.altn_icao)}</strong></span>
      ${ofp.takeoff_altn_icao ? `<span>TO-ALTN: <strong>${esc(ofp.takeoff_altn_icao)}</strong></span>` : ""}
      <span>PBN/RVSM: <strong>${esc(ofp.pbn_spec || "RNAV1")} / ${ofp.rvsm_capable === false ? "NON-RVSM" : "RVSM"}</strong></span>
      <span>AUDIT: <strong>#${esc((ofp.audit_hash || state.telemetry?.audit_hash || "-").slice(0, 8))}</strong></span>
    </div>
    <div class="summary-strip">
      <div class="summary-box"><div class="kpi-k">CRUISE PROFILE</div><div class="kpi-v">${esc(stepStr)}</div></div>
      <div class="summary-box"><div class="kpi-k">EET / DIST</div><div class="kpi-v">${String(eh).padStart(2, "0")}:${String(em).padStart(2, "0")} · ${Math.round(ofp.route_dist_nm)}NM</div></div>
      <div class="summary-box"><div class="kpi-k">BLOCK FUEL</div><div class="kpi-v">${ofp.block_fuel_kg} kg</div></div>
      <div class="summary-box"><div class="kpi-k">TRIP ${saveTotal > 0 ? `(OPT -${saveTotal}kg)` : "FUEL"}</div><div class="kpi-v">${ofp.trip_fuel_kg} kg</div></div>
      <div class="summary-box"><div class="kpi-k">TOW CG / TRIM</div><div class="kpi-v">${ofp.tow_mac}% / ${ofp.stab_trim_units}U</div></div>
      <div class="summary-box"><div class="kpi-k">UNDERLOAD</div><div class="kpi-v">${ofp.underload_kg >= 0 ? "+" : ""}${ofp.underload_kg} kg</div></div>
    </div>
    ${buildVerticalProfileSvg(ofp)}
    <div class="table-scroll">
      <div class="insp-card-head">Navigation Log (ATS Airway NAVLOG, MORA &amp; EFOB)</div>
      <table class="navlog-table">
        <thead>
          <tr><th>FIX</th><th>AWY</th><th>FL</th><th>TRK</th><th>WIND</th><th>TAS</th><th>GS</th><th>MORA</th><th>DIST</th><th>REM</th><th>ETE</th><th>CUM</th><th>BURN</th><th>EFOB(kg)</th></tr>
        </thead>
        <tbody>${navRows}</tbody>
      </table>
    </div>
    <div>
      <div class="insp-card-head">Regulatory &amp; Operational Release Audit (${esc(ofp.verdict)} · ${(ofp.checks || []).length} Checks)</div>
      <div class="audit-grid">${auditCards}</div>
    </div>
  `;
}

function renderProvenanceView(ofp: OFPReleaseUI): void {
  const dom = getDom();
  const ledger = ofp.provenance_ledger || state.provenanceLedger || [];
  const refUtc = ofp.reference_utc || state.referenceUtc || "-";
  const auditHash = ofp.audit_hash || state.telemetry?.audit_hash || "-";
  const liveAllowed = state.health?.allow_live_fetch !== false;

  const rows = ledger
    .map((item) => {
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
    })
    .join("");

  dom.ofpModalBody.innerHTML = `
    <div class="prov-toolbar">
      <div class="meta-ribbon" style="flex:1">
        <span>REF UTC: <strong>${esc(refUtc)}</strong></span>
        <span>AUDIT HASH: <strong>#${esc(auditHash)}</strong></span>
        <span>MANIFEST: <strong>#${esc((ofp.manifest_hash || "-").slice(0, 8))}</strong></span>
        <span>WIND SRC: <strong>${esc(ofp.wind_source || "-")}</strong></span>
      </div>
      <div style="display:flex;gap:6px">
        <button id="btn-sync-airports" type="button" class="btn btn-secondary" ${liveAllowed ? "" : "disabled"}>同步机场库</button>
        <button id="btn-sync-navaids" type="button" class="btn btn-secondary" ${liveAllowed ? "" : "disabled"}>同步导航台</button>
      </div>
    </div>
    <div class="table-scroll">
      <div class="insp-card-head">Full-Chain External &amp; Dataset Provenance Ledger (Folded Into DAG Cache Signature)</div>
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
    <div id="resilience-box" class="table-scroll">
      <div class="insp-card-head">External Provider Resilience (Singleflight · Circuit Breaker · Token Bucket)</div>
      <div style="font-size:11px;color:var(--ink-3);padding:4px 0">加载熔断与限流遥测中...</div>
    </div>
    <div class="prov-attrib">
      Data Attribution: METAR/TAF &amp; International SIGMETs from NOAA/NWS Aviation Weather Center (Public Domain); 8-Level 4D GFS pressure-level winds &amp; OAT via Open-Meteo.com (CC BY 4.0 — commercial/self-hosted endpoint configurable via AEROFLOW_OPEN_METEO_URL); Aerodrome, runway &amp; navaid geometry from OurAirports (Public Domain). Reference engineering data only — not certified for operational air navigation or legal dispatch release.
    </div>
  `;

  // Load live provider resilience telemetry asynchronously
  fetchResilienceStatus()
    .then((resp) => {
      const box = document.getElementById("resilience-box");
      if (!box) return;
      const providers = Object.values(resp.providers || {});
      box.innerHTML = `
        <div class="insp-card-head">External Provider Resilience (Singleflight · Circuit Breaker · Token Bucket)</div>
        <table class="prov-table">
          <thead>
            <tr><th>PROVIDER</th><th>CIRCUIT</th><th>CALLS</th><th>FAILURES</th><th>COALESCED</th><th>REJECTED</th><th>TOKENS</th></tr>
          </thead>
          <tbody>
            ${providers
              .map((p: ProviderResilienceTelemetry) => {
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
              })
              .join("")}
          </tbody>
        </table>
      `;
    })
    .catch(() => {
      const box = document.getElementById("resilience-box");
      if (box) box.innerHTML = "";
    });

  const syncAptBtn = document.getElementById("btn-sync-airports") as HTMLButtonElement | null;
  if (syncAptBtn && liveAllowed) {
    syncAptBtn.addEventListener("click", async () => {
      syncAptBtn.disabled = true;
      syncAptBtn.textContent = "同步中...";
      try {
        const r = await syncAirportsApi();
        toast(`OurAirports 机场库已原子写入 SQLite (${r.meta?.airport_count || 0} 机场)`, "success", 3600);
        await _cb.onReloadAndRecompute();
        const updated = findOfpResult(state.activeOfpNodeId);
        if (updated?.ui) renderOfpModalContent(updated.ui as unknown as OFPReleaseUI);
      } catch (err) {
        toast(err instanceof Error ? err.message : String(err), "error", 4500);
        syncAptBtn.disabled = false;
        syncAptBtn.textContent = "同步机场库";
      }
    });
  }

  const syncNavBtn = document.getElementById("btn-sync-navaids") as HTMLButtonElement | null;
  if (syncNavBtn && liveAllowed) {
    syncNavBtn.addEventListener("click", async () => {
      syncNavBtn.disabled = true;
      syncNavBtn.textContent = "同步中...";
      try {
        const r = await syncNavaidsApi();
        toast(`OurAirports 导航台已写入 SQLite (${r.meta?.navaid_count || 0} 座 VOR/DME)`, "success", 3600);
        await _cb.onReloadAndRecompute();
        const updated = findOfpResult(state.activeOfpNodeId);
        if (updated?.ui) renderOfpModalContent(updated.ui as unknown as OFPReleaseUI);
      } catch (err) {
        toast(err instanceof Error ? err.message : String(err), "error", 4500);
        syncNavBtn.disabled = false;
        syncNavBtn.textContent = "同步导航台";
      }
    });
  }
}
