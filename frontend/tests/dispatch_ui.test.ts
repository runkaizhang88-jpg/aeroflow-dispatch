/* ==========================================================================
   AeroFlow Dispatch Studio v3.0 — Automated Frontend Unit Test Suite (node:test)
   Covers antimeridian-safe 2D geo projection, WMO wind barbs, geodesic ETOPS
   rings, interactive 2D SVG map rendering, vertical profile SVG, and XSS safety.
   ========================================================================== */

import assert from "node:assert/strict";
import test from "node:test";

import {
  buildGeodesicCirclePoints,
  buildWindBarbPath,
  projectGeoBounds,
  renderInteractive2DChartSvg,
} from "../src/geo_chart";
import { buildVerticalProfileSvg } from "../src/instruments";
import { esc, shortUtc } from "../src/state";
import type { OFPReleaseUI } from "../src/types";

function sampleOfp(transPacific = false): OFPReleaseUI {
  if (transPacific) {
    return {
      flight_no: "AFL898",
      generated_utc: "2026-12-24T17:30:00Z",
      decision: "GO",
      verdict: "APPROVED · GO (ALL CLEAR)",
      dep_icao: "ZBAA",
      dest_icao: "KLAX",
      altn_icao: "KONT",
      dep: { icao: "ZBAA", lat: 40.0773, lon: 116.5967 },
      dest: { icao: "KLAX", lat: 33.9425, lon: -118.408 },
      altn: { icao: "KONT", lat: 34.056, lon: -117.601 },
      aircraft_code: "B787-9",
      registration: "B-7891",
      manifest_hash: "abcdef1234567890",
      wind_source: "manual",
      airway_spec: "A326 A593 R220 NOPAC J501 Q1",
      airspace_system: "CAAC_METRIC_RVSM",
      flight_level_label: "S1070 (FL351)",
      overflight_fee_usd: 11420,
      firs_crossed: ["ZBPE", "RKRR", "RJJJ", "UHPP", "PAZA", "KZLA"],
      cost_index: 50,
      cruise_mach: 0.85,
      effective_fl: 351,
      step_climb: {
        step_climb_recommended: true,
        initial_fl: 351,
        step_fl: 371,
        step_at_frac: 0.55,
        est_fuel_saved_kg: 1850,
        summary: "Step FL351->FL371",
      },
      etp: {
        etp_pair: "RJTT / PANC",
        etp_dist_from_dep_nm: 3100,
        etp_divert_dist_nm: 980,
        etp_frac: 0.51,
        etp_lat: 54.0,
        etp_lon: 175.0,
        oei_tas_kt: 410,
        oei_gs_back_kt: 390,
        oei_gs_fwd_kt: 430,
        etp_divert_min: 145,
        oei_driftdown_ceiling_ft: 24000,
        max_enroute_mora_ft: 12000,
        required_clearance_ft: 14000,
        driftdown_terrain_ok: true,
        etops_rule_min: 180,
        etops_required: true,
        etops_within_rule: true,
        cfs_fuel_required_kg: 15200,
        cfs_governing_scenario: "OEI_DEPRESS_FL100_KG",
      },
      restricted_for_map: [
        {
          id: "ZBP-01",
          polygon: [
            { lat: 37.8, lon: 115.2 },
            { lat: 37.8, lon: 116.1 },
            { lat: 36.8, lon: 116.1 },
            { lat: 36.8, lon: 115.2 },
          ],
        },
      ],
      sigmets_for_map: [
        {
          id: "SIG-01",
          hazard: "TURB",
          polygon: [
            { lat: 52.0, lon: 162.0 },
            { lat: 52.0, lon: 168.0 },
            { lat: 49.0, lon: 168.0 },
            { lat: 49.0, lon: 162.0 },
          ],
        },
      ],
      eet_min: 720,
      route_dist_nm: 6074.5,
      block_fuel_kg: 74000,
      trip_fuel_kg: 63000,
      underload_kg: 12000,
      tow_mac: 24.1,
      mid_cruise_mac: 23.4,
      stab_trim_units: 5.2,
      active_mels: [],
      checks: [],
      navlog: [
        { fix: "ZBAA", phase: "DEP", airway: "SID", fl: 1, trk: 65, mag_trk: 72, tas: 0, gs: 0, wind_comp: 0, mora_ft: 7800, leg_nm: 0, cum_nm: 0, rem_nm: 6074.5, leg_min: 0, cum_min: 0, leg_burn_kg: 0, efob_kg: 73500, lat: 40.0773, lon: 116.5967 },
        { fix: "NOPAC1", phase: "CRZ", airway: "NOPAC", fl: 351, trk: 55, mag_trk: 62, tas: 485, gs: 545, wind_comp: 60, mora_ft: 7000, leg_nm: 2100, cum_nm: 2100, rem_nm: 3974.5, leg_min: 230, cum_min: 230, leg_burn_kg: 22000, efob_kg: 51500, lat: 51.0, lon: 164.0 },
        { fix: "NOPAC2", phase: "CRZ", airway: "NOPAC", fl: 371, trk: 78, mag_trk: 70, tas: 485, gs: 530, wind_comp: 45, mora_ft: 8500, leg_nm: 1100, cum_nm: 3200, rem_nm: 2874.5, leg_min: 125, cum_min: 355, leg_burn_kg: 11500, efob_kg: 40000, lat: 57.0, lon: -175.0 },
        { fix: "KLAX", phase: "DEST", airway: "IRNMN2", fl: 1, trk: 138, mag_trk: 126, tas: 390, gs: 410, wind_comp: 20, mora_ft: 10500, leg_nm: 2874.5, cum_nm: 6074.5, rem_nm: 0, leg_min: 365, cum_min: 720, leg_burn_kg: 29500, efob_kg: 10500, lat: 33.9425, lon: -118.408 },
      ],
      ofp_text: "OFP TEST",
    };
  }
  return {
    flight_no: "AFL101",
    generated_utc: "2026-12-24T17:30:00Z",
    decision: "GO",
    verdict: "APPROVED · GO",
    dep_icao: "ZBAA",
    dest_icao: "ZSSS",
    altn_icao: "ZSHC",
    dep: { icao: "ZBAA", lat: 40.0773, lon: 116.5967 },
    dest: { icao: "ZSSS", lat: 31.1981, lon: 121.3343 },
    altn: { icao: "ZSHC", lat: 30.2361, lon: 120.4289 },
    aircraft_code: "B737-800",
    registration: "B-5421",
    manifest_hash: "1122334455667788",
    wind_source: "manual",
    cost_index: 35,
    cruise_mach: 0.78,
    effective_fl: 351,
    eet_min: 92,
    route_dist_nm: 586.2,
    block_fuel_kg: 6200,
    trip_fuel_kg: 4100,
    underload_kg: 5200,
    tow_mac: 21.5,
    stab_trim_units: 5.5,
    active_mels: [],
    checks: [],
    navlog: [
      { fix: "ZBAA", phase: "DEP", airway: "LADIX1D", fl: 1, trk: 158, tas: 0, gs: 0, wind_comp: 0, mora_ft: 7800, leg_nm: 0, cum_nm: 0, rem_nm: 586.2, leg_min: 0, cum_min: 0, leg_burn_kg: 0, efob_kg: 6000, lat: 40.0773, lon: 116.5967 },
      { fix: "OBLIK", phase: "CRZ", airway: "A461", fl: 351, trk: 158, tas: 450, gs: 435, wind_comp: -15, mora_ft: 4600, leg_nm: 290, cum_nm: 290, rem_nm: 296.2, leg_min: 45, cum_min: 45, leg_burn_kg: 2100, efob_kg: 3900, lat: 37.38, lon: 117.89 },
      { fix: "ZSSS", phase: "DEST", airway: "XUTGU1A", fl: 0, trk: 158, tas: 360, gs: 350, wind_comp: -10, mora_ft: 3500, leg_nm: 296.2, cum_nm: 586.2, rem_nm: 0, leg_min: 47, cum_min: 92, leg_burn_kg: 2000, efob_kg: 1900, lat: 31.1981, lon: 121.3343 },
    ],
    ofp_text: "OFP TEST",
  };
}

test("projectGeoBounds unwraps trans-Pacific antimeridian routes monotonically west-to-east", () => {
  const pts = [
    { lat: 40.08, lon: 116.6 }, // ZBAA
    { lat: 51.0, lon: 164.0 },  // NOPAC1
    { lat: 57.0, lon: -175.0 }, // NOPAC2 (+185 unwrapped)
    { lat: 33.94, lon: -118.41 }, // KLAX (+241.59 unwrapped)
  ];
  const proj = projectGeoBounds(pts, 900, 380);
  assert.equal(proj.crossesDateLine, true);
  const xs = pts.map((p) => proj.project(p.lat, p.lon).x);
  assert.ok(xs[0] < xs[1] && xs[1] < xs[2] && xs[2] < xs[3], `Expected monotonic X across 180 deg: ${xs}`);
});

test("projectGeoBounds preserves northern-latitude-above-southern-latitude orientation", () => {
  const proj = projectGeoBounds([
    { lat: 40.08, lon: 116.6 },
    { lat: 31.2, lon: 121.33 },
  ]);
  assert.equal(proj.crossesDateLine, false);
  const pNorth = proj.project(40.08, 116.6);
  const pSouth = proj.project(31.2, 121.33);
  assert.ok(pNorth.y < pSouth.y, "Higher latitude must map to smaller SVG Y");
});

test("buildWindBarbPath encodes calm, 15kt full+half barb, and 65kt pennant+barb accurately", () => {
  assert.equal(buildWindBarbPath(100, 100, 2, 270), "");
  const d15 = buildWindBarbPath(100, 100, 15, 270);
  assert.ok(d15.startsWith("M 100.0 100.0 L "), "Staff starts at waypoint center");
  // Staff + 10kt barb + 5kt half barb => 3 'M ' subpaths
  assert.equal((d15.match(/M /g) || []).length, 3);

  const d65 = buildWindBarbPath(100, 100, 65, 90);
  assert.ok(d65.includes("Z"), "50kt+ wind barb must contain closed pennant triangle (Z)");
  // Staff + 50kt pennant + 10kt full + 5kt half => 4 subpaths
  assert.equal((d65.match(/M /g) || []).length, 4);
});

test("buildGeodesicCirclePoints produces closed ring with valid geographic coordinates", () => {
  const ring = buildGeodesicCirclePoints(40.0, 178.0, 400, 36);
  assert.equal(ring.length, 37);
  for (const pt of ring) {
    assert.ok(pt.lat >= -90 && pt.lat <= 90);
    assert.ok(pt.lon >= -180 && pt.lon <= 180);
  }
  assert.ok(Math.abs(ring[0].lat - ring[ring.length - 1].lat) < 0.01);
});

test("renderInteractive2DChartSvg renders all layers and respects layer toggles", () => {
  const ofp = sampleOfp(true);
  const fullSvg = renderInteractive2DChartSvg(ofp, {
    graticule: true,
    etopsRings: true,
    hazards: true,
    windBarbs: true,
    labels: true,
  });
  assert.ok(fullSvg.includes('class="geo-layer-graticule"'));
  assert.ok(fullSvg.includes('class="geo-layer-rings"'));
  assert.ok(fullSvg.includes('class="geo-layer-hazards"'));
  assert.ok(fullSvg.includes("SIGMET TURB"));
  assert.ok(fullSvg.includes("ETP 145m"));
  assert.ok(fullSvg.includes("NOPAC1"));

  const strippedSvg = renderInteractive2DChartSvg(ofp, {
    graticule: false,
    etopsRings: false,
    hazards: false,
    windBarbs: false,
    labels: false,
  });
  assert.ok(!strippedSvg.includes('class="geo-layer-graticule"'));
  assert.ok(!strippedSvg.includes('class="geo-layer-rings"'));
  assert.ok(!strippedSvg.includes('class="geo-layer-hazards"'));
});

test("buildVerticalProfileSvg renders step-climb, ETP marker, MORA floor and OEI drift-down", () => {
  const svg = buildVerticalProfileSvg(sampleOfp(true));
  assert.ok(svg.includes("STEP FL371 (-1850kg)"));
  assert.ok(svg.includes("ETP 145m"));
  assert.ok(svg.includes("OEI DRIFT-DOWN CEILING FL240 (CLEAR)"));
  assert.ok(svg.includes("ZBAA") && svg.includes("KLAX"));
});

test("esc prevents HTML/XSS injection and shortUtc formats ISO timestamps", () => {
  assert.equal(esc('<script>alert("x&y")</script>'), "&lt;script&gt;alert(&quot;x&amp;y&quot;)&lt;/script&gt;");
  assert.equal(shortUtc("2026-12-24T17:30:00Z"), "12-24T17:30Z");
  assert.equal(shortUtc(null), "-");
});

import { parseSseChunks, rankNodeSchemas } from "../src/sse";
import type { NodeSchema } from "../src/types";

test("parseSseChunks handles split network frames, CRLF, and preserves incomplete trailing buffer", () => {
  const chunk1 = 'data: {"event":"start","total_nodes":3}\r\n\r\ndata: {"event":"node_start","node_id":"n1"';
  const r1 = parseSseChunks(chunk1);
  assert.equal(r1.events.length, 1);
  assert.equal(r1.events[0].event, "start");
  assert.equal(r1.events[0].total_nodes, 3);
  assert.ok(r1.remainder.includes('"node_id":"n1"'));

  const chunk2 = r1.remainder + ',"title":"FlightWatch"}\n\n: heartbeat\n\ndata: {"event":"coupled_iteration","iteration":2,"delta_tow_kg":11.5}\n\n';
  const r2 = parseSseChunks(chunk2);
  assert.equal(r2.events.length, 2);
  assert.equal(r2.events[0].event, "node_start");
  assert.equal(r2.events[0].node_id, "n1");
  assert.equal(r2.events[1].event, "coupled_iteration");
  assert.equal(r2.events[1].delta_tow_kg, 11.5);
  assert.equal(r2.remainder, "");
});

test("parseSseChunks safely skips malformed JSON frames without throwing", () => {
  const res = parseSseChunks('data: {broken_json}\n\ndata: {"event":"node_done","node_id":"wx","cache_hit":true}\n\n');
  assert.equal(res.events.length, 1);
  assert.equal(res.events[0].node_id, "wx");
  assert.equal(res.events[0].cache_hit, true);
});

test("rankNodeSchemas ranks prefix/exact node_type and title matches ahead of broad substring hits", () => {
  const mk = (node_type: string, title: string, subtitle: string, category: string): NodeSchema => ({
    node_type,
    title,
    subtitle,
    category,
    standard_ref: "ICAO Annex 6",
    description: "",
    spec_notes: [],
    inputs: [],
    outputs: [],
    params: [],
  });
  const list = [
    mk("RouteNavlog", "4D 航路领航", "4D A* · Divert ETP", "Navigation & Policy"),
    mk("DivertDecision", "空中改航决策", "4D Reachability · ACR/PCR", "Monitoring & Diversion"),
    mk("FlightWatch", "空中运行监控", "4D Navlog Watch · MIN/MAYDAY FUEL", "Monitoring & Diversion"),
  ];
  const ranked = rankNodeSchemas(list, "divert");
  assert.equal(ranked.length, 2);
  assert.equal(ranked[0].node_type, "DivertDecision");

  const multi = rankNodeSchemas(list, "mayday 监控");
  assert.equal(multi.length, 1);
  assert.equal(multi[0].node_type, "FlightWatch");

  assert.equal(rankNodeSchemas(list, "").length, 3);
});

import { buildOccDeskSummaryCounts, mapTimelineToGanttFlights, renderOccFleetGanttSvg } from "../src/occ_desk";

test("renderInteractive2DChartSvg renders true 2D crosswind barb even when wind_comp is zero", () => {
  const ofp = sampleOfp(false);
  ofp.navlog[1] = {
    ...ofp.navlog[1],
    wind_comp: 0,
    wind_dir_deg: 270,
    wind_speed_kt: 45,
  };
  const svg = renderInteractive2DChartSvg(ofp, {
    graticule: true,
    etopsRings: false,
    hazards: false,
    windBarbs: true,
    labels: true,
  });
  assert.ok(svg.includes('class="geo-layer-barbs"><path d="M '), "Pure crosswind must still render 2D barb");
  assert.ok(svg.includes("270°/45kt"), "Tooltip must display true 2D wind dir/speed");
});

test("renderInteractive2DChartSvg centers ETOPS rings on enroute alternates and renders coastlines", () => {
  const ofp = sampleOfp(true);
  ofp.etp = {
    ...ofp.etp!,
    etp_pair: "RJAA / PANC",
  };
  const svg = renderInteractive2DChartSvg(ofp, {
    graticule: true,
    etopsRings: true,
    hazards: false,
    windBarbs: false,
    labels: true,
  });
  assert.ok(svg.includes("ETOPS RJAA"), "ETOPS ring must center on enroute alternate RJAA");
  assert.ok(svg.includes("ETOPS PANC"), "ETOPS ring must center on enroute alternate PANC");
  assert.ok(svg.includes('class="geo-layer-coast"'), "Regional coastline layer must render");
});

test("buildOccDeskSummaryCounts aggregates GO/CAUTION/NO-GO and joint-released counts", () => {
  const counts = buildOccDeskSummaryCounts([
    { release_id: "R1", flight_no: "AFL101", dep_icao: "ZBAA", dest_icao: "ZSPD", version: 1, audit_hash: "a", decision: "GO", status: "JOINT_RELEASED", created_at_utc: "", created_by: "d1", signoffs: [] },
    { release_id: "R2", flight_no: "AFL202", dep_icao: "ZBAA", dest_icao: "ZGGG", version: 1, audit_hash: "b", decision: "CAUTION", status: "DISPATCHER_SIGNED", created_at_utc: "", created_by: "d1", signoffs: [] },
    { release_id: "R3", flight_no: "AFL303", dep_icao: "ZBAA", dest_icao: "ZULS", version: 1, audit_hash: "c", decision: "NO-GO", status: "DRAFT", created_at_utc: "", created_by: "d1", signoffs: [] },
  ]);
  assert.deepEqual(counts, { total: 3, go: 1, caution: 1, nogo: 1, jointReleased: 1 });
});

test("mapTimelineToGanttFlights maps persisted DB fleet timeline without fabricating placeholder flights", () => {
  assert.deepEqual(mapTimelineToGanttFlights([]), []);
  const emptyHtml = renderOccFleetGanttSvg([]);
  assert.ok(emptyHtml.includes("数据库尚无归档放行单"), "Empty Gantt must show honest standby notice");

  const mapped = mapTimelineToGanttFlights([
    {
      release_id: "REL-1",
      flight_no: "CCA1501",
      aircraft_reg: "B-5421",
      dep_icao: "ZBAA",
      dest_icao: "ZSSS",
      altn_icao: "ZSHC",
      dep_runway: "36R",
      dest_runway: "36L",
      version: 2,
      decision: "GO",
      status: "JOINT_RELEASED",
      lifecycle_state: "RELEASED",
      std_utc_hr: 8.5,
      duration_hr: 2.1,
      eet_min: 126,
      aftn_state: "ACKED",
      efb_status: "PILOT_ACCEPTED",
      source: "DATABASE_RELEASE_LEDGER",
    },
  ]);
  assert.equal(mapped.length, 1);
  assert.equal(mapped[0].flightNo, "CCA1501 v2");
  assert.equal(mapped[0].route, "ZBAA-ZSSS · B-5421");
  assert.equal(mapped[0].startHourUtc, 8.5);
  assert.equal(mapped[0].metaTag, "GO · PILOT_ACCEPTED");
});

test("renderOccFleetGanttSvg renders 24H UTC timeline bars colored by dispatch decision", () => {
  const svg = renderOccFleetGanttSvg([
    { id: "p1", flightNo: "CCA1501 v1", route: "ZBAA-ZSSS", decision: "GO", startHourUtc: 2, durationHr: 2.5 },
    { id: "p2", flightNo: "CCA1882 v1", route: "ZBAA-ZGGG", decision: "NO-GO", startHourUtc: 6, durationHr: 3.0 },
  ]);
  assert.ok(svg.includes("occ-gantt-svg"));
  assert.ok(svg.includes("CCA1501 v1 ZBAA-ZSSS"));
  assert.ok(svg.includes("#10b981"));
  assert.ok(svg.includes("#ef4444"));
});

import fs from "node:fs";
import path from "node:path";
import { safeCssColor } from "../src/state";

test("v9.0 esc escapes single quotes and safeCssColor blocks CSS injection payloads", () => {
  assert.equal(esc("O'Brien"), "O&#39;Brien");
  assert.equal(safeCssColor("#0ea5e9"), "#0ea5e9");
  assert.equal(safeCssColor("var(--ok)"), "var(--ok)");
  assert.equal(safeCssColor("red; background-image: url(https://evil.example/x)", "#64748b"), "#64748b");
  assert.equal(safeCssColor("expression(alert(1))", "#38bdf8"), "#38bdf8");
});

test("v9.0 web/index.html is air-gap safe with zero external Google Fonts CDN references", () => {
  const html = fs.readFileSync(path.resolve(process.cwd(), "..", "web", "index.html"), "utf-8");
  assert.ok(!html.includes("fonts.googleapis.com"), "External Google Fonts stylesheet breaks air-gapped OCC");
  assert.ok(!html.includes("fonts.gstatic.com"), "External Google Fonts preconnect breaks air-gapped OCC");
});

import {
  buildCryptoSuiteBadge,
  buildMlps3BadgeClass,
  buildNationalAirspaceSummary,
  formatProtocolEventRow,
} from "../src/national_occ";

test("v10.0 buildNationalAirspaceSummary computes 10 FIRs, high-plateau count, and compute pool stats", () => {
  const summary = buildNationalAirspaceSummary({
    firsPayload: {
      fir_count: 10,
      airport_count: 282,
      high_plateau_airport_count: 19,
      aircraft_type_count: 10,
      firs: { ZBPE: { fir: "ZBPE", name: "Beijing", name_zh: "北京", caac_bureau: "NORTH", metric_rvsm: true, transition_alt_m: 3000, transition_lvl_m: 3600 } },
    },
    timelineFlights: [
      { release_id: "R1", flight_no: "CCA4401", dep_icao: "ZUUU", dest_icao: "ZULS", decision: "GO", status: "JOINT_RELEASED", ctot_utc: "2026-12-24T19:00:00Z" },
      { release_id: "R2", flight_no: "CCA101", dep_icao: "ZBAA", dest_icao: "ZSSS", decision: "CAUTION", status: "DISPATCHER_SIGNED", ctot_utc: null },
      { release_id: "R3", flight_no: "CES512", dep_icao: "ZSPD", dest_icao: "ZGGG", decision: "NO-GO", status: "DRAFT", ctot_utc: null },
    ],
    poolStatus: { backend: "LOCAL_CONCURRENT_POOL", max_workers: 8, submitted_total: 12, completed_total: 12, failed_total: 0, in_flight: 0, avg_latency_ms: 42.5 },
  });
  assert.equal(summary.firCount, 10);
  assert.equal(summary.airportCount, 282);
  assert.equal(summary.highPlateauAirportCount, 19);
  assert.equal(summary.aircraftTypeCount, 10);
  assert.equal(summary.highPlateauFlightCount, 1);
  assert.equal(summary.goCount, 1);
  assert.equal(summary.cautionCount, 1);
  assert.equal(summary.nogoCount, 1);
  assert.equal(summary.jointReleasedCount, 1);
});

test("v10.0 buildCryptoSuiteBadge and buildMlps3BadgeClass map GM/T SM2 and MLPS3 statuses accurately", () => {
  const dual = buildCryptoSuiteBadge("DUAL");
  assert.ok(dual.includes("SM2"));
  assert.ok(dual.includes("Ed25519"));
  assert.equal(buildMlps3BadgeClass("COMPLIANT_READY"), "mlps-badge is-pass");
  assert.equal(buildMlps3BadgeClass("DEV_BASELINE"), "mlps-badge is-baseline");
  assert.equal(buildMlps3BadgeClass("ACTION_REQUIRED"), "mlps-badge is-fail");
});

test("v10.0 formatProtocolEventRow renders BeiDou/ATMB/DCS events with strict XSS escaping", () => {
  const row = formatProtocolEventRow({
    event_id: "PEVT-1",
    airline_id: "CCA",
    protocol: "BEIDOU_RDSS",
    direction: "INBOUND",
    flight_no: "CCA4401",
    severity: "WARN",
    raw_message: "$BDTXR,<script>alert(1)</script>,FOB6800",
    parsed: { fuel_alert: "OVERBURN_WARNING", fob_kg: 6800 },
    received_at_utc: "2027-01-01T12:00:00Z",
  });
  assert.ok(row.includes("BEIDOU_RDSS"));
  assert.ok(row.includes("CCA4401"));
  assert.ok(!row.includes("<script>"), "Protocol raw message must be HTML-escaped");
  assert.ok(row.includes("&lt;script&gt;"));
});

test("v10.0 web/index.html ships v10.0 badge, 3-mode OCC switcher, and remains 100% air-gap safe", () => {
  const html = fs.readFileSync(path.resolve(process.cwd(), "..", "web", "index.html"), "utf-8");
  assert.ok(html.includes("v10.0"), "Header must display v10.0 badge");
  assert.ok(html.includes('id="mode-btn-studio"'));
  assert.ok(html.includes('id="mode-btn-occ"'));
  assert.ok(html.includes('id="mode-btn-regulator"'));
  assert.ok(html.includes('id="national-occ-view"'));
  assert.ok(html.includes('id="regulator-view"'));
  assert.ok(!html.includes("unpkg.com") && !html.includes("cdn.jsdelivr.net") && !html.includes("fonts.googleapis.com"));
});



