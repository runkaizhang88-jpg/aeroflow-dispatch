/* ==========================================================================
   AeroFlow Dispatch Studio v3.0 — Interactive 2D Geographic Dispatch Chart
   Antimeridian-safe projection, ATS Airways, Aviation Wind Barbs, 4D SIGMET
   & Restricted Airspace Polygons, ETOPS / Alternate Rings, Pan/Zoom & Tooltips.
   ========================================================================== */

import { esc } from "./state";
import type { GeoPolygonFeature, NavlogLeg, OFPReleaseUI } from "./types";

export interface GeoProjection {
  width: number;
  height: number;
  crossesDateLine: boolean;
  minLat: number;
  maxLat: number;
  minLon: number;
  maxLon: number;
  midLatRad: number;
  normLon: (lon: number) => number;
  project: (lat: number, lon: number) => { x: number; y: number };
}

export interface GeoLayerToggles {
  graticule: boolean;
  etopsRings: boolean;
  hazards: boolean;
  windBarbs: boolean;
  labels: boolean;
}

/**
 * Build an aspect-preserving, antimeridian-safe equirectangular projection
 * covering all route fixes, airports, alternates, and nearby hazard geometry.
 */
export function projectGeoBounds(
  points: Array<{ lat: number; lon: number }>,
  width = 900,
  height = 380,
  pad = 36
): GeoProjection {
  const valid = points.filter((p) => Number.isFinite(p.lat) && Number.isFinite(p.lon));
  if (valid.length === 0) {
    valid.push({ lat: 35, lon: 115 }, { lat: 30, lon: 122 });
  }
  const rawLons = valid.map((p) => p.lon);
  const crossesDateLine = Math.max(...rawLons) - Math.min(...rawLons) > 180;
  const normLon = (lon: number): number => (crossesDateLine && lon < 0 ? lon + 360 : lon);

  const lats = valid.map((p) => p.lat);
  const lons = valid.map((p) => normLon(p.lon));

  let minLat = Math.min(...lats);
  let maxLat = Math.max(...lats);
  let minLon = Math.min(...lons);
  let maxLon = Math.max(...lons);

  const latSpan = Math.max(maxLat - minLat, 3.0);
  const lonSpan = Math.max(maxLon - minLon, 4.0);
  minLat = Math.max(-85, minLat - latSpan * 0.22);
  maxLat = Math.min(85, maxLat + latSpan * 0.22);
  minLon = minLon - lonSpan * 0.16;
  maxLon = maxLon + lonSpan * 0.16;

  const midLatRad = (((minLat + maxLat) / 2) * Math.PI) / 180;
  const cosLat = Math.max(0.25, Math.cos(midLatRad));

  // Preserve geographic aspect ratio cleanly inside the SVG viewport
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
    project: (lat: number, lon: number) => ({
      x: offsetX + (normLon(lon) - minLon) * cosLat * scale,
      y: offsetY + (maxLat - lat) * scale,
    }),
  };
}

/**
 * Generate spherical geodesic ring coordinates around (centerLat, centerLon) for a radius in NM.
 * Used for ETOPS 120m/180m circles and Destination Alternate coverage rings.
 */
export function buildGeodesicCirclePoints(
  centerLat: number,
  centerLon: number,
  radiusNm: number,
  segments = 48
): Array<{ lat: number; lon: number }> {
  const R_NM = 3440.065;
  const angDist = radiusNm / R_NM;
  const lat1 = (centerLat * Math.PI) / 180;
  const lon1 = (centerLon * Math.PI) / 180;
  const pts: Array<{ lat: number; lon: number }> = [];

  for (let i = 0; i <= segments; i++) {
    const brng = (2 * Math.PI * i) / segments;
    const sinLat2 = Math.sin(lat1) * Math.cos(angDist) + Math.cos(lat1) * Math.sin(angDist) * Math.cos(brng);
    const lat2 = Math.asin(Math.max(-1, Math.min(1, sinLat2)));
    const lon2 =
      lon1 +
      Math.atan2(
        Math.sin(brng) * Math.sin(angDist) * Math.cos(lat1),
        Math.cos(angDist) - Math.sin(lat1) * Math.sin(lat2)
      );
    let lonDeg = (lon2 * 180) / Math.PI;
    if (lonDeg > 180) lonDeg -= 360;
    if (lonDeg < -180) lonDeg += 360;
    pts.push({ lat: (lat2 * 180) / Math.PI, lon: lonDeg });
  }
  return pts;
}

/**
 * Construct an authentic WMO/ICAO meteorological wind barb SVG path centered at (cx, cy).
 * Staff points into the wind (meteorological wind direction); flags/barbs encode 50 / 10 / 5 kt.
 */
export function buildWindBarbPath(
  cx: number,
  cy: number,
  windSpeedKt: number,
  windDirFromDeg: number,
  staffLen = 22
): string {
  const spd = Math.max(0, Math.round(windSpeedKt / 5) * 5);
  if (spd < 5) {
    return "";
  }
  // Direction FROM which wind blows in SVG coordinates (North = -Y, East = +X)
  const rad = (windDirFromDeg * Math.PI) / 180;
  const dx = Math.sin(rad);
  const dy = -Math.cos(rad);
  // Perpendicular vector (barbs point clockwise / right side in Northern Hemisphere)
  const px = Math.cos(rad);
  const py = Math.sin(rad);

  const tipX = cx + dx * staffLen;
  const tipY = cy + dy * staffLen;
  const parts: string[] = [`M ${cx.toFixed(1)} ${cy.toFixed(1)} L ${tipX.toFixed(1)} ${tipY.toFixed(1)}`];

  let rem = spd;
  let pos = staffLen;
  const step = 3.8;
  const fullLen = 8.0;
  const halfLen = 4.4;

  // 50 kt pennants
  while (rem >= 50 && pos > 5) {
    const x1 = cx + dx * pos;
    const y1 = cy + dy * pos;
    const x2 = cx + dx * (pos - step) + px * fullLen;
    const y2 = cy + dy * (pos - step) + py * fullLen;
    const x3 = cx + dx * (pos - step * 1.6);
    const y3 = cy + dy * (pos - step * 1.6);
    parts.push(`M ${x1.toFixed(1)} ${y1.toFixed(1)} L ${x2.toFixed(1)} ${y2.toFixed(1)} L ${x3.toFixed(1)} ${y3.toFixed(1)} Z`);
    rem -= 50;
    pos -= step * 2.0;
  }
  // 10 kt full barbs
  while (rem >= 10 && pos > 3) {
    const bx = cx + dx * pos;
    const by = cy + dy * pos;
    const ex = bx + px * fullLen + dx * 1.8;
    const ey = by + py * fullLen + dy * 1.8;
    parts.push(`M ${bx.toFixed(1)} ${by.toFixed(1)} L ${ex.toFixed(1)} ${ey.toFixed(1)}`);
    rem -= 10;
    pos -= step;
  }
  // 5 kt half barb
  if (rem >= 5 && pos > 2) {
    const bx = cx + dx * pos;
    const by = cy + dy * pos;
    const ex = bx + px * halfLen + dx * 1.0;
    const ey = by + py * halfLen + dy * 1.0;
    parts.push(`M ${bx.toFixed(1)} ${by.toFixed(1)} L ${ex.toFixed(1)} ${ey.toFixed(1)}`);
  }

  return parts.join(" ");
}

/**
 * Render the complete 2D Geographic Dispatch Map SVG string (pure, testable).
 */
export function renderInteractive2DChartSvg(
  ofp: OFPReleaseUI,
  toggles: GeoLayerToggles,
  viewZoom = 1,
  panX = 0,
  panY = 0
): string {
  const W = 900;
  const H = 376;
  const nav = ofp.navlog || [];
  const basePts: Array<{ lat: number; lon: number }> = nav.map((n) => ({ lat: n.lat, lon: n.lon }));
  if (ofp.dep) basePts.push({ lat: ofp.dep.lat, lon: ofp.dep.lon });
  if (ofp.dest) basePts.push({ lat: ofp.dest.lat, lon: ofp.dest.lon });
  if (ofp.altn) basePts.push({ lat: ofp.altn.lat, lon: ofp.altn.lon });
  if (ofp.altn2) basePts.push({ lat: ofp.altn2.lat, lon: ofp.altn2.lon });

  const proj = projectGeoBounds(basePts, W, H, 38);

  // 1. Lat/Lon Graticule
  let gratSvg = "";
  if (toggles.graticule) {
    const latStep = proj.maxLat - proj.minLat > 25 ? 10 : 5;
    const lonStep = proj.maxLon - proj.minLon > 45 ? 15 : 5;
    const lines: string[] = [];
    const latStart = Math.ceil(proj.minLat / latStep) * latStep;
    for (let la = latStart; la <= proj.maxLat; la += latStep) {
      const p1 = proj.project(la, proj.minLon);
      const p2 = proj.project(la, proj.maxLon);
      lines.push(
        `<line x1="0" y1="${p1.y.toFixed(1)}" x2="${W}" y2="${p2.y.toFixed(1)}" stroke="rgba(44,58,80,0.45)" stroke-width="0.8" stroke-dasharray="3 4" />`,
        `<text x="8" y="${(p1.y - 3).toFixed(1)}" fill="#52657d" font-size="8.5" font-family="JetBrains Mono">${Math.abs(la)}°${la >= 0 ? "N" : "S"}</text>`
      );
    }
    const lonStart = Math.ceil(proj.minLon / lonStep) * lonStep;
    for (let lo = lonStart; lo <= proj.maxLon; lo += lonStep) {
      const dispLon = lo > 180 ? lo - 360 : lo;
      const p1 = proj.project(proj.minLat, dispLon);
      lines.push(
        `<line x1="${p1.x.toFixed(1)}" y1="0" x2="${p1.x.toFixed(1)}" y2="${H}" stroke="rgba(44,58,80,0.45)" stroke-width="0.8" stroke-dasharray="3 4" />`,
        `<text x="${(p1.x + 3).toFixed(1)}" y="${H - 7}" fill="#52657d" font-size="8.5" font-family="JetBrains Mono">${Math.abs(dispLon)}°${dispLon >= 0 ? "E" : "W"}</text>`
      );
    }
    gratSvg = `<g class="geo-layer-graticule">${lines.join("")}</g>`;
  }

  // 1b. Subtle Regional Coastline Reference Polylines (East Asia, Japan/Korea, Alaska/US West Coast)
  const COASTLINES: Array<Array<[number, number]>> = [
    // China East Coast + Bohai + South China Sea
    [[40.0, 124.2], [38.9, 121.6], [39.0, 117.8], [37.5, 122.1], [35.5, 119.6], [31.2, 121.9], [28.0, 121.2], [24.5, 118.1], [22.3, 114.2], [20.0, 110.3]],
    // Korean Peninsula
    [[39.8, 124.4], [37.5, 126.4], [34.8, 126.4], [35.1, 129.1], [38.5, 128.4], [40.2, 128.9]],
    // Japan Honshu / Hokkaido / Kyushu
    [[31.5, 130.5], [33.8, 130.9], [34.6, 135.5], [35.6, 139.8], [38.3, 141.0], [41.4, 141.4], [43.2, 145.6], [45.4, 141.9], [41.8, 140.1], [37.9, 139.0], [35.5, 133.2], [33.5, 130.2]],
    // Kamchatka & Aleutian Arc
    [[51.0, 156.7], [53.0, 158.7], [56.5, 162.5], [60.0, 165.0]],
    [[52.8, 173.0], [51.9, -176.6], [53.9, -166.5], [55.2, -162.7], [59.8, -151.8], [61.2, -149.9], [60.5, -145.7], [58.3, -134.4]],
    // North America West Coast (BC -> California)
    [[54.3, -130.3], [49.2, -123.1], [47.6, -122.4], [42.0, -124.3], [37.8, -122.5], [34.0, -118.5], [32.7, -117.2]],
  ];
  let coastSvg = "";
  if (toggles.graticule) {
    const cEls: string[] = [];
    for (const seg of COASTLINES) {
      const projected = seg.map(([la, lo]) => proj.project(la, lo));
      const inView = projected.some((q) => q.x >= -80 && q.x <= W + 80 && q.y >= -80 && q.y <= H + 80);
      if (!inView) continue;
      const pts = projected.map((q) => `${q.x.toFixed(1)},${q.y.toFixed(1)}`).join(" ");
      cEls.push(`<polyline points="${pts}" fill="none" stroke="rgba(100,116,139,0.28)" stroke-width="1.1" stroke-linejoin="round" />`);
    }
    coastSvg = `<g class="geo-layer-coast">${cEls.join("")}</g>`;
  }

  // 2. ETOPS & Alternate Range Circles (centered on ACTUAL enroute ETOPS alternates, never blindly dep/dest)
  const KNOWN_ETOPS_APTS: Record<string, { lat: number; lon: number }> = {
    ZBAA: { lat: 40.0799, lon: 116.6031 },
    ZSPD: { lat: 31.1443, lon: 121.8083 },
    RJAA: { lat: 35.7647, lon: 140.3864 },
    RJCC: { lat: 42.7752, lon: 141.6923 },
    UHPP: { lat: 53.1679, lon: 158.4539 },
    PADK: { lat: 51.8780, lon: -176.6460 },
    PANC: { lat: 61.1744, lon: -149.9964 },
    CYVR: { lat: 49.1967, lon: -123.1815 },
    KSEA: { lat: 47.4502, lon: -122.3088 },
    KSFO: { lat: 37.6213, lon: -122.3790 },
  };
  let ringsSvg = "";
  if (toggles.etopsRings) {
    const ringEls: string[] = [];
    const etopsRule = ofp.etp?.etops_rule_min || 0;
    if (etopsRule > 0 && ofp.etp) {
      const rNm = Math.round((etopsRule / 60) * (ofp.etp.oei_tas_kt || 390));
      const anchors: Array<{ icao: string; lat: number; lon: number }> = [];
      if (Array.isArray(ofp.etp.etops_alternates) && ofp.etp.etops_alternates.length > 0) {
        anchors.push(...ofp.etp.etops_alternates);
      } else if (ofp.etp.etp_pair) {
        const pairCodes = ofp.etp.etp_pair
          .split(/[^A-Z0-9]+/)
          .map((s) => s.trim().toUpperCase())
          .filter((s) => s.length === 4);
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
        const ringPts = buildGeodesicCirclePoints(a.lat, a.lon, Math.min(rNm, 1350), 48)
          .map((pt) => {
            const q = proj.project(pt.lat, pt.lon);
            return `${q.x.toFixed(1)},${q.y.toFixed(1)}`;
          })
          .join(" ");
        const pc = proj.project(a.lat, a.lon);
        ringEls.push(
          `<polyline points="${ringPts}" fill="rgba(245,158,11,0.04)" stroke="rgba(245,158,11,0.55)" stroke-width="1.2" stroke-dasharray="6 4" />`,
          `<circle cx="${pc.x.toFixed(1)}" cy="${pc.y.toFixed(1)}" r="3" fill="#f59e0b" />`,
          `<text x="${(pc.x + 6).toFixed(1)}" y="${(pc.y + 3).toFixed(1)}" fill="#fbbf24" font-size="8" font-family="JetBrains Mono">ETOPS ${esc(a.icao)}</text>`
        );
      }
    }
    // Destination Alternate 200 NM operating circle
    if (ofp.dest) {
      const altnPts = buildGeodesicCirclePoints(ofp.dest.lat, ofp.dest.lon, 200, 40)
        .map((pt) => {
          const q = proj.project(pt.lat, pt.lon);
          return `${q.x.toFixed(1)},${q.y.toFixed(1)}`;
        })
        .join(" ");
      ringEls.push(
        `<polyline points="${altnPts}" fill="rgba(251,146,60,0.04)" stroke="rgba(251,146,60,0.45)" stroke-width="1.1" stroke-dasharray="4 4" />`
      );
    }
    ringsSvg = `<g class="geo-layer-rings">${ringEls.join("")}</g>`;
  }

  // 3. 4D Restricted Airspace & Live NOAA SIGMET Polygons
  let hazardsSvg = "";
  if (toggles.hazards) {
    const drawPolyList = (
      list: GeoPolygonFeature[] | undefined,
      fill: string,
      stroke: string,
      tagPrefix: string
    ): string =>
      (list || [])
        .map((item) => {
          const poly = item.polygon || [];
          if (poly.length < 3) return "";
          const projected = poly.map((p) => proj.project(p.lat, p.lon));
          // Skip far-away global SIGMETs outside the padded chart viewport
          const inView = projected.some(
            (q) => q.x >= -120 && q.x <= W + 120 && q.y >= -120 && q.y <= H + 120
          );
          if (!inView) return "";
          const ptsStr = projected.map((q) => `${q.x.toFixed(1)},${q.y.toFixed(1)}`).join(" ");
          const cx = projected.reduce((s, q) => s + q.x, 0) / projected.length;
          const cy = projected.reduce((s, q) => s + q.y, 0) / projected.length;
          const lbl = item.hazard
            ? `${tagPrefix} ${item.hazard}`
            : `${tagPrefix} ${item.id || ""}`;
          return `
            <polygon points="${ptsStr}" fill="${fill}" stroke="${stroke}" stroke-width="1.2" stroke-dasharray="4 2" />
            <text x="${cx.toFixed(1)}" y="${cy.toFixed(1)}" fill="${stroke}" font-size="8.5" font-weight="700" font-family="JetBrains Mono" text-anchor="middle">${esc(lbl.trim())}</text>
          `;
        })
        .join("");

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

  // 4. ATS Airway Route & Alternate Vectors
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

  // 5. True 2D Meteorological Wind Barbs & Waypoints
  let barbsSvg = "";
  const wptsSvg = routePts
    .map((p, idx) => {
      const isEnd = idx === 0 || idx === routePts.length - 1;
      const fill = idx === 0 ? "#10b981" : idx === routePts.length - 1 ? "#38bdf8" : "#93c5fd";
      const lg: NavlogLeg = p.lg;
      if (toggles.windBarbs && !isEnd) {
        const hasTrueVec = Number.isFinite(lg.wind_speed_kt) && Number.isFinite(lg.wind_dir_deg);
        const barbSpd = hasTrueVec ? Number(lg.wind_speed_kt) : Math.abs(lg.wind_comp || 0);
        const fromDir = hasTrueVec
          ? Number(lg.wind_dir_deg)
          : lg.wind_comp < 0
            ? lg.trk
            : (lg.trk + 180) % 360;
        if (barbSpd >= 5) {
          const barbD = buildWindBarbPath(p.x, p.y, barbSpd, fromDir, 22);
          if (barbD) {
            barbsSvg += `<path d="${barbD}" fill="none" stroke="#38bdf8" stroke-width="1.35" opacity="0.88" />`;
          }
        }
      }
      const windLabel =
        Number.isFinite(lg.wind_dir_deg) && Number.isFinite(lg.wind_speed_kt)
          ? `${String(Math.round(Number(lg.wind_dir_deg))).padStart(3, "0")}°/${Math.round(Number(lg.wind_speed_kt))}kt (${lg.wind_comp >= 0 ? "+" : ""}${lg.wind_comp}kt)`
          : `${lg.wind_comp >= 0 ? "+" : ""}${lg.wind_comp}kt`;
      const tipText = `${lg.fix} · ${lg.airway} (${lg.path_terminator || "TF"}) · FL${lg.fl} · TT ${String(lg.trk).padStart(3, "0")}°/MT ${String(lg.mag_trk ?? lg.trk).padStart(3, "0")}° · Wind ${windLabel} · EFOB ${lg.efob_kg}kg`;
      const showLbl = toggles.labels && (isEnd || routePts.length <= 12 || idx % 2 === 0);
      const lblY = idx === 0 ? p.y - 10 : idx === routePts.length - 1 ? p.y - 10 : p.y + (idx % 2 === 0 ? -9 : 15);
      return `
        <g class="geo-wpt-hit" data-tip="${esc(tipText)}">
          <circle cx="${p.x.toFixed(1)}" cy="${p.y.toFixed(1)}" r="${isEnd ? 5.5 : 3.6}" fill="${fill}" stroke="#090c11" stroke-width="1.5" />
          ${
            showLbl
              ? `<text x="${p.x.toFixed(1)}" y="${lblY.toFixed(1)}" fill="${isEnd ? "#edf2f7" : "#9aa8bc"}" font-size="${isEnd ? 10.5 : 8.5}" font-weight="${isEnd ? 700 : 600}" font-family="JetBrains Mono" text-anchor="middle">${esc(lg.fix)}</text>`
              : ""
          }
        </g>
      `;
    })
    .join("");

  // 6. ETP Diamond Marker
  let etpSvg = "";
  if (ofp.etp && Number.isFinite(ofp.etp.etp_lat) && Number.isFinite(ofp.etp.etp_lon)) {
    const pe = proj.project(ofp.etp.etp_lat, ofp.etp.etp_lon);
    const etpTip = `ETP (${ofp.etp.etp_pair}) · ${ofp.etp.etp_divert_min}m · CFS ${ofp.etp.cfs_fuel_required_kg}kg (${ofp.etp.cfs_governing_scenario || "OEI"})`;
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

/**
 * Mount the interactive 2D geographic dispatch chart with live zoom/pan,
 * layer toggles, and hover waypoint/ETP inspection tooltip into a container.
 */
export function mountInteractive2DChart(container: HTMLElement, ofp: OFPReleaseUI): void {
  const toggles: GeoLayerToggles = {
    graticule: true,
    etopsRings: true,
    hazards: true,
    windBarbs: true,
    labels: true,
  };
  let zoom = 1.0;
  let panX = 0;
  let panY = 0;
  let dragging = false;
  let dragStart = { x: 0, y: 0, px: 0, py: 0 };

  const rerouteNote = ofp.avoidance_applied
    ? `<span class="tag-chip ok">4D AUTO-REROUTED</span>`
    : `<span class="tag-chip live">${esc(ofp.airspace_system || "RVSM")}</span>`;

  container.innerHTML = `
    <div class="geo-chart-wrap">
      <div class="geo-toolbar">
        <div class="geo-toolbar-left">
          <strong>2D Interactive Dispatch Chart</strong>
          ${rerouteNote}
          <span class="mono-chip">FIRs: ${esc((ofp.firs_crossed || []).join(" → ") || "-")}</span>
          <span class="mono-chip">OVERFLIGHT $${Number(ofp.overflight_fee_usd || 0).toFixed(0)}</span>
        </div>
        <div class="geo-toolbar-right">
          <button type="button" class="geo-layer-btn is-active" data-layer="hazards">SIGMET / R-Zone</button>
          <button type="button" class="geo-layer-btn is-active" data-layer="etopsRings">ETOPS / ALTN Rings</button>
          <button type="button" class="geo-layer-btn is-active" data-layer="windBarbs">Wind Barbs</button>
          <button type="button" class="geo-layer-btn is-active" data-layer="graticule">Grid</button>
          <span class="hud-sep"></span>
          <button type="button" class="geo-zoom-btn" data-zoom="out">−</button>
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

  const host = container.querySelector<HTMLElement>(".geo-svg-host")!;
  const tip = container.querySelector<HTMLElement>(".geo-tooltip")!;
  const stage = container.querySelector<HTMLElement>(".geo-stage")!;

  const redraw = () => {
    host.innerHTML = renderInteractive2DChartSvg(ofp, toggles, zoom, panX, panY);
    const resetBtn = container.querySelector<HTMLButtonElement>('[data-zoom="reset"]');
    if (resetBtn) resetBtn.textContent = `${Math.round(zoom * 100)}%`;

    host.querySelectorAll<SVGGElement>(".geo-wpt-hit").forEach((g) => {
      g.addEventListener("mouseenter", () => {
        tip.textContent = g.dataset.tip || "";
        tip.hidden = !tip.textContent;
      });
      g.addEventListener("mouseleave", () => {
        tip.hidden = true;
      });
    });
  };

  container.querySelectorAll<HTMLButtonElement>(".geo-layer-btn").forEach((btn) => {
    btn.addEventListener("click", () => {
      const k = btn.dataset.layer as keyof GeoLayerToggles;
      toggles[k] = !toggles[k];
      btn.classList.toggle("is-active", toggles[k]);
      redraw();
    });
  });

  container.querySelectorAll<HTMLButtonElement>(".geo-zoom-btn").forEach((btn) => {
    btn.addEventListener("click", () => {
      const act = btn.dataset.zoom;
      if (act === "in") zoom = Math.min(3.5, zoom * 1.25);
      else if (act === "out") zoom = Math.max(0.65, zoom / 1.25);
      else {
        zoom = 1.0;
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
    const vp = host.querySelector<SVGGElement>(".geo-viewport-g");
    if (vp) vp.setAttribute("transform", `translate(${panX.toFixed(1)} ${panY.toFixed(1)}) scale(${zoom.toFixed(3)})`);
  });
  window.addEventListener("mouseup", () => {
    dragging = false;
  });

  redraw();
}
