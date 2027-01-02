/* ==========================================================================
   AeroFlow Dispatch Studio v3.0 — OFP Drawer, 2D Geo Map, Vertical Profile,
   ICAO Doc 4444 FPL / AFTN / ACARS & Full-Chain Provenance Ledger
   ========================================================================== */

import {
  fetchResilienceStatus,
  saveReleaseApi,
  syncAirportsApi,
  syncNavaidsApi,
} from "./api";
import { mountInteractive2DChart } from "./geo_chart";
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
  const navRows = (ofp.navlog || [])
    .map((lg) => {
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
          <td>${String(lg.trk).padStart(3, "0")}/${String(mt).padStart(3, "0")}°</td>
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

  const flDisp = ofp.flight_level_label || `FL${ofp.effective_fl}`;
  const stepStr = ofp.step_climb?.step_climb_recommended
    ? `${flDisp}→FL${ofp.step_climb.step_fl}`
    : `${flDisp} / M${ofp.cruise_mach.toFixed(2)}`;
  const saveTotal =
    Number(ofp.step_climb?.est_fuel_saved_kg || 0) + Number(ofp.redispatch_saved_kg || 0);
  const cc = ofp.coupled_convergence;
  const ccText = cc ? `${cc.iterations} IT · ${cc.branches_evaluated ?? 1}B · Δ${cc.delta_tow_kg}kg` : "";
  const dpFix = ofp.redispatch_dp?.optimal_dp_fix;
  const cnAir = ofp.china_airspace;
  const cnFirs = cnAir?.firs_crossed?.length ? cnAir.firs_crossed.join("→") : "";
  const oxyEsc = ofp.high_plateau_oxygen_escape || cnAir?.high_plateau_oxygen_escape;
  const oxyText = oxyEsc?.is_high_plateau_ops
    ? `${oxyEsc.compliant ? "PASS" : "FAIL"} (${oxyEsc.required_oxygen_min}/${oxyEsc.available_oxygen_min}m)`
    : "";

  dom.ofpModalBody.innerHTML = `
    <div class="meta-ribbon">
      <span>REF UTC: <strong>${esc(ofp.reference_utc || ofp.generated_utc || "-")}</strong></span>
      <span>ROUTE (4D A*): <strong>${esc(ofp.airway_spec || "DCT")}</strong></span>
      <span>MODEL: <strong>${esc(ofp.perf_model_source || "BADA4_TEM")}</strong></span>
      <span>AIRSPACE: <strong>${esc(ofp.airspace_system || "RVSM")}</strong></span>
      ${cnFirs ? `<span>CAAC FIR: <strong>${esc(cnFirs)}</strong></span>` : ""}
      ${oxyText ? `<span>OXY-ESC: <strong>${esc(oxyText)}</strong></span>` : ""}
      <span>FEE: <strong>$${Number(ofp.overflight_fee_usd || 0).toFixed(0)}</strong></span>
      ${ofp.block_fuel_volume_l ? `<span>FUEL VOL: <strong>${ofp.block_fuel_volume_l}L @${ofp.fuel_density_kg_l ?? 0.804}</strong></span>` : ""}
      ${dpFix ? `<span>DP OPT: <strong>${esc(dpFix)}</strong></span>` : ""}
      ${ccText ? `<span>COUPLED: <strong>${esc(ccText)}</strong></span>` : ""}
      <span>AUDIT: <strong>#${esc((ofp.audit_hash || state.telemetry?.audit_hash || "-").slice(0, 8))}</strong></span>
    </div>
    <div class="summary-strip">
      <div class="summary-box"><div class="kpi-k">CRUISE PROFILE</div><div class="kpi-v">${esc(stepStr)}</div></div>
      <div class="summary-box"><div class="kpi-k">EET / DIST</div><div class="kpi-v">${String(eh).padStart(2, "0")}:${String(em).padStart(2, "0")} · ${Math.round(ofp.route_dist_nm)}NM</div></div>
      <div class="summary-box"><div class="kpi-k">BLOCK FUEL</div><div class="kpi-v">${ofp.block_fuel_kg} kg</div></div>
      <div class="summary-box"><div class="kpi-k">TRIP ${saveTotal > 0 ? `(OPT -${saveTotal}kg)` : "FUEL"}</div><div class="kpi-v">${ofp.trip_fuel_kg} kg</div></div>
      <div class="summary-box"><div class="kpi-k">TOW / MID CG</div><div class="kpi-v">${ofp.tow_mac}% / ${ofp.mid_cruise_mac ?? ofp.tow_mac}%</div></div>
      <div class="summary-box"><div class="kpi-k">UNDERLOAD</div><div class="kpi-v">${ofp.underload_kg >= 0 ? "+" : ""}${ofp.underload_kg} kg</div></div>
    </div>
    ${buildVerticalProfileSvg(ofp)}
    <div class="table-scroll">
      <div class="insp-card-head">Navigation Log (ARINC 424-20 Path Terminators · WMM-2025 TT/MT · MORA &amp; EFOB)</div>
      <table class="navlog-table">
        <thead>
          <tr><th>FIX</th><th>AWY</th><th>PT</th><th>FL</th><th>TT/MT</th><th>WIND</th><th>TAS</th><th>GS</th><th>MORA</th><th>DIST</th><th>REM</th><th>ETE</th><th>CUM</th><th>BURN</th><th>EFOB</th></tr>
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

function renderGeoMapView(ofp: OFPReleaseUI): void {
  const dom = getDom();
  dom.ofpModalBody.innerHTML = `<div id="geo-map-mount"></div>`;
  const mount = document.getElementById("geo-map-mount");
  if (mount) {
    mountInteractive2DChart(mount, ofp);
  }
}

function renderIcaoFplView(ofp: OFPReleaseUI): void {
  const dom = getDom();
  const items = ofp.fpl_items || {};
  const itemRows = [
    ["Item 7 · Aircraft ID", items.item7 || ofp.flight_no],
    ["Item 8 · Flight Rules / Type", items.item8 || "IS"],
    ["Item 9 · Type / Wake Cat", items.item9 || ofp.aircraft_code],
    ["Item 10 · COM/NAV/SURV (RVSM/PBN)", items.item10 || "-"],
    ["Item 13 · Departure & EOBT", items.item13 || ofp.dep_icao],
    ["Item 15 · Speed / Level / Route", items.item15 || ofp.airway_spec || "DCT"],
    ["Item 16 · Dest / EET / Alternates", items.item16 || ofp.dest_icao],
    ["Item 18 · Other Info (PBN/DOF/EET)", items.item18 || "-"],
    ["Item 19 · Endurance / POB / SAR", items.item19 || "-"],
  ]
    .map(
      ([k, v]) => `<tr><td style="width:240px;color:var(--ink-2)"><strong>${esc(k)}</strong></td><td>${esc(v)}</td></tr>`
    )
    .join("");

  dom.ofpModalBody.innerHTML = `
    <div class="table-scroll">
      <div class="insp-card-head">ICAO Doc 4444 Flight Plan Fields (Items 3–19 · Dynamic RVSM/PBN/Metric Level Mapping)</div>
      <table class="prov-table">
        <tbody>${itemRows}</tbody>
      </table>
    </div>
    <div class="fpl-grid">
      <div class="fpl-card">
        <div class="fpl-card-head">
          <strong>ICAO FPL (Doc 4444)</strong>
          <button type="button" class="btn btn-secondary btn-copy-block" data-copy="fpl">复制 FPL</button>
        </div>
        <pre class="ofp-raw-pre fpl-pre">${esc(ofp.icao_fpl || "N/A")}</pre>
      </div>
      <div class="fpl-card">
        <div class="fpl-card-head">
          <strong>AFTN Filing Message</strong>
          <button type="button" class="btn btn-secondary btn-copy-block" data-copy="aftn">复制 AFTN</button>
        </div>
        <pre class="ofp-raw-pre fpl-pre">${esc(ofp.aftn_message || "N/A")}</pre>
      </div>
      <div class="fpl-card">
        <div class="fpl-card-head">
          <strong>ACARS Cockpit Dispatch Uplink</strong>
          <button type="button" class="btn btn-secondary btn-copy-block" data-copy="acars">复制 ACARS</button>
        </div>
        <pre class="ofp-raw-pre fpl-pre">${esc(ofp.acars_uplink || "N/A")}</pre>
      </div>
    </div>
    <div class="fpl-card" style="margin-top:10px">
      <div class="fpl-card-head">
        <strong>ARINC 633-3 FlightPlan &amp; WeightAndBalance XML (Bidirectional OCC Schema)</strong>
        <button type="button" class="btn btn-secondary btn-copy-block" data-copy="arinc633">复制 ARINC 633 XML</button>
      </div>
      <pre class="ofp-raw-pre fpl-pre" style="max-height:220px">${esc(ofp.arinc633_xml || "N/A")}</pre>
    </div>
  `;

  dom.ofpModalBody.querySelectorAll<HTMLButtonElement>(".btn-copy-block").forEach((btn) => {
    btn.addEventListener("click", () => {
      const k = btn.dataset.copy;
      const txt =
        k === "fpl"
          ? ofp.icao_fpl
          : k === "aftn"
          ? ofp.aftn_message
          : k === "arinc633"
          ? ofp.arinc633_xml
          : ofp.acars_uplink;
      if (txt) {
        navigator.clipboard?.writeText(txt).then(() => toast(`已复制 ${k?.toUpperCase()} 报文`, "success"));
      }
    });
  });
}

function renderProvenanceView(ofp: OFPReleaseUI): void {
  const dom = getDom();
  const ledger = ofp.provenance_ledger || state.provenanceLedger || [];
  const refUtc = ofp.reference_utc || state.referenceUtc || "-";
  const auditHash = ofp.audit_hash || state.telemetry?.audit_hash || "-";
  const kernelSha = ofp.code_manifest?.kernel_sha256 || state.health?.kernel_sha256 || "-";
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
        <span>KERNEL SHA: <strong>#${esc(String(kernelSha).slice(0, 10))}</strong></span>
        <span>MANIFEST: <strong>#${esc((ofp.manifest_hash || "-").slice(0, 8))}</strong></span>
      </div>
      <div style="display:flex;gap:6px">
        <button id="btn-sync-airports" type="button" class="btn btn-secondary" ${liveAllowed ? "" : "disabled"}>同步机场库</button>
        <button id="btn-sync-navaids" type="button" class="btn btn-secondary" ${liveAllowed ? "" : "disabled"}>同步导航台</button>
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
        <tbody>${rows || `<tr><td colspan="9" style="color:var(--ink-3)">暂无审计记录</td></tr>`}</tbody>
      </table>
    </div>
    <div id="resilience-box" class="table-scroll">
      <div class="insp-card-head">External Provider Resilience (Singleflight · Circuit Breaker · Token Bucket)</div>
      <div style="font-size:11px;color:var(--ink-3);padding:4px 0">加载熔断与限流遥测中...</div>
    </div>
    <div class="prov-attrib">
      Data Attribution: METAR/TAF &amp; SIGMETs from NOAA/NWS Aviation Weather Center (Public Domain); WAFS GRIB2 (0.25° statutory adapter) &amp; PCHIP 9-Level 4D GFS advisory fallback via Open-Meteo.com; Aerodrome/navaid geometry from OurAirports &amp; ARINC 424-20 CIFP. Performance uses BADA 4.x TEM or attached OEM SCAP packages; engineering reference unless paired with certified operator OEM SCAP &amp; statutory WAFS/AIS feeds.
    </div>
  `;

  fetchResilienceStatus()
    .then((resp) => {
      const box = document.getElementById("resilience-box");
      if (!box) return;
      const rawMap = resp.providers || {};
      const coord = (rawMap as Record<string, unknown>)["_coordination"] as { backend?: string } | undefined;
      const providers = Object.entries(rawMap)
        .filter(([k]) => !k.startsWith("_"))
        .map(([, v]) => v);
      box.innerHTML = `
        <div class="insp-card-head">External Provider Resilience (Coordinator: ${esc(coord?.backend || "local_memory")})</div>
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
