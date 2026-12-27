/* ==========================================================================
   AeroFlow Dispatch Studio — Inline Avionics Instruments & Vertical Profile
   ========================================================================== */

import { esc } from "./state";
import type { OFPReleaseUI, RunwayPerfUI } from "./types";

export interface InstrumentCallbacks {
  onOpenOfp: (nodeId: string) => void;
}

export function renderInstrument(
  widget: string,
  ui: Record<string, unknown>,
  nodeId: string,
  callbacks: InstrumentCallbacks
): HTMLElement {
  const el = document.createElement("div");

  if (widget === "mel_status") {
    const active = Boolean(ui.active);
    const tags = ((ui.tags as string[]) || [])
      .map((t) => `<span class="tag-chip ${active ? "" : "muted"}">${esc(t)}</span>`)
      .join("");
    el.innerHTML = `<div class="tag-row">${tags}</div>`;
    return el;
  }

  if (widget === "wx_panel") {
    const meta = (ui._meta as Record<string, unknown>) || {};
    const status = String(meta.overall_status || "VALID");
    const srcLabel = meta.mode === "LIVE_NOAA" ? "LIVE · NOAA METAR+TAF" : "MANUAL METAR+TAF";
    const statusCls = status === "VALID" ? "ok" : "danger";
    const header = `
      <div class="wx-source-bar">
        <span>${esc(srcLabel)}</span>
        <span class="tag-chip ${statusCls}">${esc(status)}</span>
      </div>
    `;
    const rows = ["dep", "dest", "altn", "altn2", "to_altn"].map((k) => {
      const w = ui[k] as Record<string, unknown> | undefined;
      if (!w) return "";
      if (!w.is_valid) {
        const errs = (w.validation_errors as string[]) || [];
        const reason = errs[0] || String(w.data_status || "INVALID");
        return `
          <div class="strip-row">
            <span><span class="strip-icao">${esc(w.icao)}</span> ${esc(w.role)}</span>
            <span class="tag-chip danger" title="${esc(reason)}">${esc(w.data_status)}</span>
          </div>`;
      }
      const vis = Number(w.eta_vis_m ?? w.vis_m ?? 9999);
      const ceilNum = Number(w.eta_ceiling_m ?? w.ceiling_m ?? 3000);
      const ceil = ceilNum >= 3000 ? "UNL" : `${ceilNum}m`;
      const wc = (w.wind_components as Record<string, number>) || {};
      const tafEval = (w.taf_eval as Record<string, unknown>) || {};
      const tafTag = tafEval.available && Number(tafEval.worst_vis_m ?? 9999) < Number(w.vis_m ?? 9999)
        ? `<span class="tag-chip" title="TAF ETA±1h window governs">TAF</span>`
        : "";
      const flag = w.eta_has_ts || w.has_thunderstorm
        ? `<span class="tag-chip danger">TS</span>`
        : w.eta_is_wet || w.is_wet_runway
        ? `<span class="tag-chip">WET</span>`
        : tafTag;
      return `
        <div class="strip-row">
          <span><span class="strip-icao">${esc(w.icao)}</span> ${esc(w.role)}</span>
          <span>${vis}m · ${ceil} · XW ${wc.peak_crosswind_kt ?? 0}kt</span>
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
    const prov = (ui.provenance as Record<string, unknown>) || {};
    const isLive = prov.mode === "LIVE" || prov.mode === "CACHED_LIVE";
    const sigCnt = Number(ui.sigmet_count || 0);
    const catRisk = String(ui.cat_risk || "LOW");
    const tropFl = Number(ui.avg_tropopause_fl || 380);
    const header = `
      <div class="wx-source-bar">
        <span>${isLive ? "LIVE · 4D GFS 9-LVL" : "MANUAL PROFILE"} · TROP FL${tropFl}</span>
        <span class="tag-chip ${catRisk === "HIGH" ? "danger" : isLive ? "live" : "muted"}">CAT ${esc(catRisk)} · ${sigCnt} SIG</span>
      </div>
    `;
    const samples = (ui.samples as Array<Record<string, unknown>>) || [];
    const rows = samples.slice(0, 4).map((s) => {
      const dir = String(Math.round(Number(s.wind_dir_deg || 0))).padStart(3, "0");
      const spd = Math.round(Number(s.wind_speed_kt || 0));
      const comp = Math.round(Number(s.wind_comp_kt || 0));
      const oat = Number(s.oat_c || 0);
      return `
        <div class="strip-row">
          <span class="strip-icao">${esc(s.ident)}</span>
          <span>${dir}°/${spd}kt (${comp >= 0 ? "+" : ""}${comp}kt)</span>
          <span>${oat >= 0 ? "+" : ""}${oat}°C</span>
        </div>`;
    });
    el.innerHTML = header + rows.join("");
    return el;
  }

  if (widget === "notam_panel") {
    const dataStatus = String(ui.data_status || "VALID");
    const feedWarn = dataStatus !== "VALID"
      ? `<div class="verdict-bar NO-GO"><span>NOTAM FEED ${esc(dataStatus)}</span></div>`
      : "";
    const alerts = (ui.alerts as Array<Record<string, string>>) || [];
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
    const p = ui as unknown as RunwayPerfUI;
    const depRwycc = p.dep_rwycc ?? (p.dep_surface === "DRY" ? 6 : 5);
    const destRwycc = p.dest_rwycc ?? (p.dest_surface === "DRY" ? 6 : 5);
    const depSurfCls = depRwycc <= 2 ? "danger" : depRwycc <= 5 ? "" : "ok";
    const destSurfCls = destRwycc <= 2 ? "danger" : destRwycc <= 5 ? "" : "ok";
    const flapLbl = (p.selected_flap || "FLAP_5").replace("FLAP_", "FLAP ");
    const flxLbl = p.flex_temp_c !== undefined && p.flex_temp_c !== null ? `FLX ${p.flex_temp_c}°C` : "TOGA";
    const vStr = p.v1_kt ? `V1 ${p.v1_kt} · VR ${p.vr_kt} · V2 ${p.v2_kt} kt` : `2SEG ${p.est_2seg_grad_pct}%`;
    el.innerHTML = `
      <div class="rwy-perf-grid">
        <div class="strip-row">
          <span><span class="strip-icao">${esc(p.dep_icao)}</span> TORA ${p.dep_tora_m}m</span>
          <span>${esc(flapLbl)} · ${esc(flxLbl)}</span>
          <span class="tag-chip ${depSurfCls}">RWYCC ${depRwycc}</span>
        </div>
        <div class="strip-row">
          <span>V-SPEEDS</span>
          <span>${esc(vStr)}</span>
          <span class="tag-chip ${p.rwycc_prohibited ? "danger" : "ok"}">${p.rwycc_prohibited ? "PROHIBITED" : esc(p.to_limiting_factor)}</span>
        </div>
        <div class="strip-row">
          <span>TO LIMITS</span>
          <span>FLL ${p.fll_mtow_kg} · 2SEG ${p.climb_2seg_mtow_kg}${p.vmbe_mtow_kg ? ` · VMBE ${p.vmbe_mtow_kg}` : ""}</span>
        </div>
        <div class="strip-row">
          <span><span class="strip-icao">${esc(p.dest_icao)}</span> LDA ${p.dest_lda_m}m</span>
          <span>REQ ${p.req_lda_m}m · DA ${p.dep_density_alt_ft}ft</span>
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
    const segments = (ui.segments as Array<{ label: string; kg: number; color: string }>) || [];
    const segs = segments
      .filter((s) => s.kg > 0)
      .map((s) => `<div style="width:${(s.kg / total) * 100}%;background:${s.color}" title="${esc(s.label)}: ${s.kg}kg"></div>`)
      .join("");
    const cells = segments
      .map((s) => `<div class="fuel-cell"><span><i class="swatch" style="background:${s.color}"></i>${esc(s.label)}</span><strong>${s.kg}</strong></div>`)
      .join("");
    const stepSave = Number(ui.step_climb_saving_kg || 0);
    const redispSave = Number(ui.redispatch_saved_kg || 0);
    const tnk = ui.tankering as { recommended?: boolean; net_savings_usd?: number } | undefined;
    const tnkSave = tnk?.recommended ? Math.round(Number(tnk.net_savings_usd || 0)) : 0;
    const optBadges = (stepSave > 0 || redispSave > 0 || tnkSave > 0)
      ? `<div class="tag-row" style="margin-top:6px">
          ${stepSave > 0 ? `<span class="tag-chip ok">STEP -${stepSave}kg</span>` : ""}
          ${redispSave > 0 ? `<span class="tag-chip live">REDISP -${redispSave}kg</span>` : ""}
          ${tnkSave > 0 ? `<span class="tag-chip ok">TANKER +$${tnkSave}</span>` : ""}
        </div>`
      : "";
    el.innerHTML = `<div class="fuel-bar">${segs}</div><div class="fuel-ledger">${cells}</div>${optBadges}`;
    return el;
  }

  if (widget === "cg_envelope") {
    el.innerHTML = buildCgSvg(ui);
    return el;
  }

  if (widget === "compliance_matrix") {
    const checks = (ui.checks as Array<{ code: string; clause: string; detail: string; status: string }>) || [];
    const decision = String(ui.decision || "NO-GO");
    const pills = checks
      .map((c) => `<div class="gate-pill ${esc(c.status)}" title="${esc(`${c.clause}: ${c.detail}`)}"><span>${esc(c.code)}</span><span>${esc(c.status)}</span></div>`)
      .join("");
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
        <span>${esc(ui.flight_no)} · ${esc(ui.dep_icao)}-${esc(ui.dest_icao)}</span>
        <span>${esc(decision)}</span>
      </div>
      <button type="button" class="ofp-card-btn">打开 OFP · 2D 航图 &amp; FPL</button>
    `;
    el.querySelector(".ofp-card-btn")?.addEventListener("click", (e) => {
      e.stopPropagation();
      callbacks.onOpenOfp(nodeId);
    });
    return el;
  }

  if (widget === "scenario_diff") {
    const a = ui.plan_a as Record<string, number | string>;
    const b = ui.plan_b as Record<string, number | string>;
    const d = ui.deltas as Record<string, number>;
    const f = (v: number, u: string) => `${v > 0 ? "+" : ""}${v}${u}`;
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
        <span>${esc(fuelState.replace(/_/g, " "))} · ${esc(ui.nearest_fix)} FL${esc(ui.current_fl)}</span>
        <span style="font-family:var(--mono)">${pct.toFixed(0)}%</span>
      </div>
      <div class="watch-progress-track">
        <div class="watch-progress-fill ${stateCls}" style="width:${pct.toFixed(1)}%"></div>
      </div>
      <div class="strip-row">
        <span>${esc(ui.dep_icao)} → ${esc(ui.dest_icao)}</span>
        <span>REM ${esc(ui.dist_to_dest_nm)}NM · ETE ${esc(ui.eta_remaining_min)}m</span>
      </div>
      <div class="strip-row">
        <span>EFOB Δ ${delta >= 0 ? "+" : ""}${delta}kg</span>
        <span>LDG ${estLdg} / MIN ${minLine} / RES ${resLine}kg</span>
      </div>
      ${rdAct !== "N/A" ? `<div class="strip-row"><span>REDISPATCH DP</span><span class="tag-chip">${esc(rdAct)}</span></div>` : ""}
      <div class="watch-note">${esc(ui.dest_status_note || "")}</div>
    `;
    return el;
  }

  if (widget === "divert_panel") {
    const action = String(ui.action || "CONTINUE");
    const bannerCls =
      action === "MAYDAY_NEAREST_SUITABLE" ? "NO-GO" : action === "DIVERT" ? "CAUTION" : "GO";
    const alts = (ui.alternates as Array<Record<string, unknown>>) || [];
    const rows = alts
      .slice(0, 4)
      .map((a) => {
        const ok = Boolean(a.feasible);
        const tagCls = ok ? "ok" : "danger";
        const tagTxt = ok ? `${a.score}` : "NO";
        return `
          <tr>
            <td style="font-weight:700;color:${ok ? "var(--ink-1)" : "var(--ink-3)"}">${esc(a.icao)}</td>
            <td>${esc(a.dist_nm)}NM · ${esc(a.ete_min)}m</td>
            <td>${esc(a.pred_ldg_efob_kg)}kg</td>
            <td><span class="tag-chip ${tagCls}" title="${esc(a.disqualify_reason || a.wx_summary || "FEASIBLE")}">${esc(tagTxt)}</span></td>
          </tr>`;
      })
      .join("");
    el.innerHTML = `
      <div class="verdict-bar ${bannerCls}" style="margin-bottom:6px">
        <span>${esc(action === "DIVERT" ? `DIVERT → ${ui.recommended_icao || "-"}` : action.replace(/_/g, " "))}</span>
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

/* -------------------- Antimeridian-Safe Route SVG -------------------- */

interface GeoPoint {
  icao?: string;
  ident?: string;
  phase?: string;
  lat: number;
  lon: number;
}

function buildRouteSvg(ui: Record<string, unknown>): string {
  const dep = ui.dep as GeoPoint;
  const dest = ui.dest as GeoPoint;
  const altn = ui.altn as GeoPoint;
  const altn2 = ui.altn2 as GeoPoint | null | undefined;
  const fixes = (ui.fixes as GeoPoint[]) || [];
  const etp = ui.etp as { etp_lat?: number; etp_lon?: number; etp_divert_min?: number } | undefined;
  const hazards = ui.hazards as { sigmet_hits?: unknown[]; restricted_hits?: unknown[] } | undefined;

  const rawPts: GeoPoint[] = [dep, dest, altn, ...(altn2 ? [altn2] : []), ...fixes];
  // Detect antimeridian crossing (e.g. trans-Pacific ZBAA -> KLAX)
  const rawLons = rawPts.map((p) => p.lon);
  const crossesDateLine = Math.max(...rawLons) - Math.min(...rawLons) > 180;
  const normLon = (lon: number): number => (crossesDateLine && lon < 0 ? lon + 360 : lon);

  const lats = rawPts.map((p) => p.lat);
  const lons = rawPts.map((p) => normLon(p.lon));
  const latSpan = Math.max(Math.max(...lats) - Math.min(...lats), 2.0);
  const lonSpan = Math.max(Math.max(...lons) - Math.min(...lons), 3.0);
  const minLat = Math.min(...lats) - latSpan * 0.16;
  const maxLat = Math.max(...lats) + latSpan * 0.16;
  const minLon = Math.min(...lons) - lonSpan * 0.12;
  const maxLon = Math.max(...lons) + lonSpan * 0.12;

  const W = 310;
  const H = 114;
  const P = 18;
  const pr = (lat: number, lon: number) => ({
    x: P + ((normLon(lon) - minLon) / Math.max(maxLon - minLon, 0.1)) * (W - P * 2),
    y: H - P - ((lat - minLat) / Math.max(maxLat - minLat, 0.1)) * (H - P * 2),
  });

  const pDep = pr(dep.lat, dep.lon);
  const pDest = pr(dest.lat, dest.lon);
  const pAltn = pr(altn.lat, altn.lon);
  const pAltn2 = altn2 ? pr(altn2.lat, altn2.lon) : null;
  const fixLine = fixes
    .map((f) => {
      const q = pr(f.lat, f.lon);
      return `${q.x.toFixed(1)},${q.y.toFixed(1)}`;
    })
    .join(" ");

  const enrDots = fixes
    .filter((f) => f.phase !== "DEP" && f.phase !== "DEST")
    .map((f) => {
      const q = pr(f.lat, f.lon);
      return `<circle cx="${q.x.toFixed(1)}" cy="${q.y.toFixed(1)}" r="2" fill="#93c5fd" />`;
    })
    .join("");

  const altn2Svg = pAltn2 && altn2
    ? `
      <line x1="${pDest.x.toFixed(1)}" y1="${pDest.y.toFixed(1)}" x2="${pAltn2.x.toFixed(1)}" y2="${pAltn2.y.toFixed(1)}" stroke="#f59e0b" stroke-width="1.3" stroke-dasharray="3 3" opacity="0.85" />
      <circle cx="${pAltn2.x.toFixed(1)}" cy="${pAltn2.y.toFixed(1)}" r="2.8" fill="#f59e0b" stroke="#090c11" stroke-width="1.1" />
      <text x="${pAltn2.x.toFixed(1)}" y="${(pAltn2.y - 7).toFixed(1)}" fill="#f59e0b" font-size="8" font-weight="600" font-family="JetBrains Mono" text-anchor="middle">${esc(altn2.icao)}</text>
    `
    : "";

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
  const hazardBadge = sigCnt > 0 || resCnt > 0
    ? `<rect x="${W - 86}" y="5" width="80" height="14" rx="3" fill="rgba(239,68,68,0.22)" stroke="#ef4444" stroke-width="0.8" />
       <text x="${W - 46}" y="14.5" fill="#fca5a5" font-size="7.5" font-weight="700" font-family="JetBrains Mono" text-anchor="middle">${sigCnt > 0 ? `SIGMET ×${sigCnt}` : `R-ZONE ×${resCnt}`}</text>`
    : "";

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

/* -------------------- CG Envelope SVG -------------------- */

function buildCgSvg(ui: Record<string, unknown>): string {
  const poly = (ui.envelope as Array<{ mac: number; weight_kg: number }>) || [];
  const pts = (ui.points as Array<{ label: string; mac: number; weight_kg: number; ok: boolean; color: string }>) || [];
  const limits = (ui.limits as { mtow: number; mlw: number }) || { mtow: 79000, mlw: 66000 };

  const macs = [...poly.map((p) => p.mac), ...pts.map((p) => p.mac)];
  const wts = [...poly.map((p) => p.weight_kg), ...pts.map((p) => p.weight_kg)];
  const minM = Math.floor(Math.min(...macs) - 3);
  const maxM = Math.ceil(Math.max(...macs) + 3);
  const minW = Math.floor((Math.min(...wts) - 2000) / 1000) * 1000;
  const maxW = Math.ceil((Math.max(...wts) + 2500) / 1000) * 1000;

  const W = 310;
  const H = 132;
  const PL = 34;
  const PR = 12;
  const PT = 12;
  const PB = 18;
  const mx = (m: number) => PL + ((m - minM) / Math.max(maxM - minM, 1)) * (W - PL - PR);
  const my = (w: number) => H - PB - ((w - minW) / Math.max(maxW - minW, 1)) * (H - PT - PB);

  const polyStr = poly.map((p) => `${mx(p.mac).toFixed(1)},${my(p.weight_kg).toFixed(1)}`).join(" ");
  const trajStr = pts.map((p) => `${mx(p.mac).toFixed(1)},${my(p.weight_kg).toFixed(1)}`).join(" ");
  const mtowY = my(limits.mtow).toFixed(1);
  const mlwY = my(limits.mlw).toFixed(1);

  const dots = pts
    .map((p, i) => {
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
    })
    .join("");

  return `
    <svg class="inst-svg" height="132" viewBox="0 0 ${W} ${H}">
      <rect width="${W}" height="${H}" rx="4" fill="#090c11" />
      <line x1="${PL}" y1="${mtowY}" x2="${W - PR}" y2="${mtowY}" stroke="rgba(245,158,11,0.35)" stroke-dasharray="3 3" />
      <text x="${PL - 4}" y="${Number(mtowY) + 3}" fill="#f59e0b" font-size="8" font-family="JetBrains Mono" text-anchor="end">${(limits.mtow / 1000).toFixed(0)}t</text>
      <line x1="${PL}" y1="${mlwY}" x2="${W - PR}" y2="${mlwY}" stroke="rgba(16,185,129,0.35)" stroke-dasharray="3 3" />
      <text x="${PL - 4}" y="${Number(mlwY) + 3}" fill="#10b981" font-size="8" font-family="JetBrains Mono" text-anchor="end">${(limits.mlw / 1000).toFixed(0)}t</text>
      <polygon points="${polyStr}" fill="rgba(16,185,129,0.1)" stroke="#10b981" stroke-width="1.5" />
      <polyline points="${trajStr}" fill="none" stroke="rgba(237,242,247,0.45)" stroke-width="1.2" stroke-dasharray="2 2" />
      ${dots}
      <text x="${W / 2}" y="${H - 4}" fill="#5f7086" font-size="8" font-family="JetBrains Mono" text-anchor="middle">${esc(ui.aircraft_code)} · CG ENVELOPE (%MAC)</text>
    </svg>
  `;
}

/* -------------------- Vertical Flight Profile SVG Chart (OFP Modal) -------------------- */

export function buildVerticalProfileSvg(ofp: OFPReleaseUI): string {
  const nav = ofp.navlog || [];
  if (nav.length < 2) {
    return `<div class="insp-card" style="color:var(--ink-3)">航段数据不足，无法绘制纵剖面图。</div>`;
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

  const sx = (nm: number) => PL + (Math.min(Math.max(nm, 0), totalDist) / totalDist) * (W - PL - PR);
  const sy = (fl: number) => H - PB - (Math.min(Math.max(fl, 0), maxFl) / maxFl) * (H - PT - PB);

  // Horizontal FL gridlines
  const flTicks = [0, 100, 200, 300, 350, 400].filter((f) => f <= maxFl);
  const gridLines = flTicks
    .map((fl) => {
      const y = sy(fl).toFixed(1);
      return `
        <line x1="${PL}" y1="${y}" x2="${W - PR}" y2="${y}" stroke="rgba(44,56,76,0.55)" stroke-width="1" stroke-dasharray="${fl === 0 ? "" : "2 4"}" />
        <text x="${PL - 6}" y="${(Number(y) + 3).toFixed(1)}" fill="#5f7086" font-size="9.5" font-family="JetBrains Mono" text-anchor="end">FL${String(fl).padStart(3, "0")}</text>
      `;
    })
    .join("");

  // MORA Terrain Safety Floor polygon
  const moraPts: string[] = [];
  nav.forEach((lg, idx) => {
    const nm = lg.cum_nm ?? (idx === 0 ? 0 : totalDist - lg.rem_nm);
    const moraFl = Number(lg.mora_ft ?? 8000) / 100;
    moraPts.push(`${sx(nm).toFixed(1)},${sy(moraFl).toFixed(1)}`);
  });
  const baseLineY = sy(0).toFixed(1);
  const moraPoly = `${sx(0).toFixed(1)},${baseLineY} ${moraPts.join(" ")} ${sx(totalDist).toFixed(1)},${baseLineY}`;

  // OEI Drift-Down ceiling horizontal dashed line
  const oeiCeilFl = ofp.etp ? Math.round(ofp.etp.oei_driftdown_ceiling_ft / 100) : 220;
  const oeiY = sy(oeiCeilFl);
  const oeiOk = ofp.etp ? ofp.etp.driftdown_terrain_ok : true;
  const oeiColor = oeiOk ? "#f59e0b" : "#ef4444";

  // Flight profile trajectory line & area fill
  const profilePts = nav.map((lg, idx) => {
    const nm = lg.cum_nm ?? (idx === 0 ? 0 : totalDist - lg.rem_nm);
    return { x: sx(nm), y: sy(lg.fl), lg, nm };
  });
  const profileLine = profilePts.map((p) => `${p.x.toFixed(1)},${p.y.toFixed(1)}`).join(" ");
  const profileArea = `${profilePts[0].x.toFixed(1)},${baseLineY} ${profileLine} ${profilePts[profilePts.length - 1].x.toFixed(1)},${baseLineY}`;

  // ETP Vertical Marker (top pill clamped cleanly inside chart bounds)
  let etpMarker = "";
  if (ofp.etp && ofp.etp.etp_dist_from_dep_nm > 0) {
    const ex = sx(ofp.etp.etp_dist_from_dep_nm);
    const pillW = 148;
    const pillX = Math.min(Math.max(ex - pillW / 2, PL + 4), W - PR - pillW - 4);
    etpMarker = `
      <line x1="${ex.toFixed(1)}" y1="22" x2="${ex.toFixed(1)}" y2="${H - PB}" stroke="#fb923c" stroke-width="1.3" stroke-dasharray="4 3" />
      <rect x="${pillX.toFixed(1)}" y="5" width="${pillW}" height="16" rx="3" fill="rgba(251,146,60,0.18)" stroke="#fb923c" stroke-width="0.9" />
      <text x="${(pillX + pillW / 2).toFixed(1)}" y="16" fill="#fdba74" font-size="8.5" font-weight="700" font-family="JetBrains Mono" text-anchor="middle">ETP ${ofp.etp.etp_divert_min}m · ${esc(ofp.etp.etp_pair)}</text>
    `;
  }

  // Step-Climb annotation (placed neatly below the step point so it never collides with top ETP pill)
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

  // Fix nodes & X-axis labels (thin labels if > 10 waypoints)
  const labelStep = profilePts.length > 10 ? 2 : 1;
  const fixMarks = profilePts
    .map((p, idx) => {
      const showLbl = idx === 0 || idx === profilePts.length - 1 || idx % labelStep === 0;
      const dotColor = idx === 0 ? "#10b981" : idx === profilePts.length - 1 ? "#38bdf8" : "#93c5fd";
      return `
        <circle cx="${p.x.toFixed(1)}" cy="${p.y.toFixed(1)}" r="${idx === 0 || idx === profilePts.length - 1 ? 3.8 : 2.6}" fill="${dotColor}" stroke="#090c11" stroke-width="1.2" />
        ${
          showLbl
            ? `<text x="${p.x.toFixed(1)}" y="${H - PB + 13}" fill="#9aa8bc" font-size="8.5" font-family="JetBrains Mono" text-anchor="middle">${esc(p.lg.fix)}</text>
               <text x="${p.x.toFixed(1)}" y="${H - PB + 24}" fill="#5f7086" font-size="7.5" font-family="JetBrains Mono" text-anchor="middle">${Math.round(p.nm)}nm</text>`
            : ""
        }
      `;
    })
    .join("");

  const oeiLblText = `OEI DRIFT-DOWN CEILING FL${oeiCeilFl} (${oeiOk ? "CLEAR" : "TERRAIN CONFLICT"})`;

  return `
    <div class="vprof-card">
      <div class="vprof-head">
        <div class="insp-card-head" style="margin-bottom:0">Vertical Flight Profile · Step-Climb · OEI Drift-Down &amp; MORA Terrain Clearance</div>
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
