/* ==========================================================================
   AeroFlow Dispatch Studio v8.0 — Real DB-Backed OCC Multi-Flight Desk
   24H Fleet Timeline from persisted releases/AFTN/EFB, Fleet Blast Radius
   Analyzer, active release queue, and preset batch runner.
   ========================================================================== */

import {
  computeBlastRadiusApi,
  executeWorkflowApi,
  fetchFleetTimelineApi,
  fetchWorkflowById,
  listReleasesApi,
} from "./api";
import { esc, getDom, state, toast } from "./state";
import type { BlastRadiusResponse, FleetTimelineFlight, PersistedReleaseSummary } from "./types";

export interface OccDeskCallbacks {
  onLoadPreset: (wfId: string) => Promise<void>;
  onOpenReleaseSignoff: (releaseId: string) => Promise<void>;
}

let _callbacks: OccDeskCallbacks | null = null;
let _batchSummary: Record<string, { decision: string; ms: number; hash: string }> = {};
let _lastBlastResult: BlastRadiusResponse | null = null;
let _lastBlastQuery = { airport_icao: "ZBAA", runway_ident: "", aircraft_reg: "" };

export function initOccDeskCallbacks(cbs: OccDeskCallbacks): void {
  _callbacks = cbs;
}

export function buildOccDeskSummaryCounts(releases: PersistedReleaseSummary[]): {
  total: number;
  go: number;
  caution: number;
  nogo: number;
  jointReleased: number;
} {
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

export interface OccGanttFlight {
  id: string;
  flightNo: string;
  route: string;
  decision: string;
  startHourUtc: number;
  durationHr: number;
  metaTag?: string;
}

export function mapTimelineToGanttFlights(
  timelineFlights: FleetTimelineFlight[]
): OccGanttFlight[] {
  return timelineFlights.map((f) => {
    const startHr = Number.isFinite(f.std_utc_hr) ? f.std_utc_hr : 0;
    const durHr = Number.isFinite(f.duration_hr) && f.duration_hr > 0 ? f.duration_hr : 1.5;
    const tail = f.aircraft_reg ? ` · ${f.aircraft_reg}` : "";
    const statusBit = f.efb_status && f.efb_status !== "PENDING" ? f.efb_status : f.lifecycle_state;
    return {
      id: f.release_id,
      flightNo: `${f.flight_no} v${f.version}`,
      route: `${f.dep_icao}-${f.dest_icao}${tail}`,
      decision: f.decision,
      startHourUtc: startHr,
      durationHr: durHr,
      metaTag: `${f.decision} · ${statusBit}`,
    };
  });
}

export function renderOccFleetGanttSvg(flights: OccGanttFlight[]): string {
  const w = 820;
  const rowH = 26;
  const topPad = 24;
  const leftPad = 196;
  const rightPad = 16;
  const plotW = w - leftPad - rightPad;

  if (!flights.length) {
    return `<div style="background:#0a1320;border:1px solid var(--line-1);border-radius:6px;padding:16px 14px;font-size:12px;color:#94a3b8;text-align:center">数据库尚无归档放行单 — 执行工作流并点击「归档放行单」后，此处将按真实 STD/EET、EFB 与 AFTN CTOT 实时渲染 24H UTC 机队运行甘特图（不再使用虚构占位航班）。</div>`;
  }

  const h = Math.max(88, topPad + flights.length * rowH + 10);

  const ticks: string[] = [];
  for (let hr = 0; hr <= 24; hr += 3) {
    const x = leftPad + (hr / 24) * plotW;
    ticks.push(
      `<line x1="${x.toFixed(1)}" y1="${topPad - 4}" x2="${x.toFixed(1)}" y2="${h - 6}" stroke="#233246" stroke-width="1"/>` +
        `<text x="${x.toFixed(1)}" y="14" text-anchor="middle" fill="#7c93ad" font-size="9.5" font-family="monospace">${String(hr).padStart(2, "0")}Z</text>`
    );
  }

  const rows = flights
    .map((fl, idx) => {
      const y = topPad + idx * rowH;
      const clampedStart = Math.max(0, Math.min(23.5, fl.startHourUtc));
      const x1 = leftPad + (clampedStart / 24) * plotW;
      const bw = Math.max(46, (Math.min(24 - clampedStart, Math.max(0.8, fl.durationHr)) / 24) * plotW);
      const dec = (fl.decision || "STANDBY").toUpperCase();
      const fill = dec === "GO" ? "#10b981" : dec === "CAUTION" ? "#f59e0b" : dec === "NO-GO" ? "#ef4444" : "#38bdf8";
      const statusSuffix = fl.metaTag && fl.metaTag.includes("·") ? fl.metaTag.split("·").slice(1).join("·").trim() : "";
      const suffixEl = statusSuffix
        ? `<text x="${Math.min(w - rightPad - 4, x1 + bw + 6).toFixed(1)}" y="${y + 15.5}" fill="#94a3b8" font-size="8.8" font-family="monospace">${esc(statusSuffix.slice(0, 16))}</text>`
        : "";
      return (
        `<text x="8" y="${y + 16}" fill="#dbe7f3" font-size="10" font-family="monospace">${esc(fl.flightNo)} ${esc(fl.route)}</text>` +
        `<rect x="${x1.toFixed(1)}" y="${y + 4}" width="${bw.toFixed(1)}" height="17" rx="4" fill="${fill}" fill-opacity="0.88"/>` +
        `<text x="${(x1 + 5).toFixed(1)}" y="${y + 15.5}" fill="#06111c" font-size="8.8" font-weight="700" font-family="monospace">${esc(dec)}</text>` +
        suffixEl
      );
    })
    .join("");

  return `<svg class="occ-gantt-svg" viewBox="0 0 ${w} ${h}" width="100%" style="background:#0a1320;border:1px solid var(--line-1);border-radius:6px;display:block">${ticks.join("")}${rows}</svg>`;
}

function renderBlastRadiusPanel(): string {
  const res = _lastBlastResult;
  const resultHtml = !res
    ? `<div style="font-size:11.5px;color:var(--ink-3);margin-top:8px">输入受 NOTAM 影响的机场/跑道（如 <code>ZBAA</code> / <code>36R</code>）或新开 MEL 故障机号（如 <code>B-5421</code>），实时检索数据库内受影响的活跃放行单。</div>`
    : res.impacted_count === 0
    ? `<div style="font-size:11.5px;color:#a7f3d0;margin-top:8px">✓ 爆炸半径评估完成（共扫描 ${res.total_active_flights} 班活跃归档）：<strong>0 班受影响</strong>。</div>`
    : `
      <div style="margin-top:8px">
        <div style="font-size:11.5px;color:#fecaca;margin-bottom:6px"><strong>⚠ 命中 ${res.impacted_count} / ${res.total_active_flights} 班活跃归档需重算放行：</strong></div>
        <div class="ofp-table-wrap">
          <table class="ofp-table">
            <thead><tr><th>航班</th><th>航段</th><th>机号</th><th>影响原因</th><th>操作</th></tr></thead>
            <tbody>
              ${res.impacted_flights
                .map(
                  (f) => `
                  <tr>
                    <td><strong>${esc(f.flight_no)}</strong> <span class="mono-chip">v${f.version}</span></td>
                    <td>${esc(f.dep_icao)} → ${esc(f.dest_icao)}</td>
                    <td>${esc(f.aircraft_reg || "-")}</td>
                    <td style="font-size:11px;color:#fde68a">${esc((f.impact_reasons || []).join("; "))}</td>
                    <td><button type="button" class="btn btn-secondary btn-occ-signoff" data-rid="${esc(f.release_id)}" style="height:22px;padding:0 8px;font-size:11px">处置 / 双签</button></td>
                  </tr>`
                )
                .join("")}
            </tbody>
          </table>
        </div>
      </div>
    `;

  return `
    <div class="ofp-section" style="margin-bottom:14px">
      <div class="ofp-section-head">
        <h4>机队爆炸半径影响评估 (Fleet Blast Radius Analyzer · DB Live Query)</h4>
      </div>
      <div style="display:flex;gap:8px;flex-wrap:wrap;align-items:center">
        <input id="blast-apt" class="field-input" style="max-width:120px" placeholder="机场 ICAO (ZBAA)" value="${esc(_lastBlastQuery.airport_icao)}" />
        <input id="blast-rwy" class="field-input" style="max-width:110px" placeholder="跑道 (如 36R)" value="${esc(_lastBlastQuery.runway_ident)}" />
        <input id="blast-reg" class="field-input" style="max-width:120px" placeholder="机号 (如 B-5421)" value="${esc(_lastBlastQuery.aircraft_reg)}" />
        <button type="button" id="btn-run-blast" class="btn btn-primary" style="height:28px;padding:0 12px;font-size:11.5px">评估影响航班</button>
      </div>
      <div id="blast-radius-result">${resultHtml}</div>
    </div>
  `;
}

export async function openOccDeskModal(): Promise<void> {
  const dom = getDom();
  dom.occDeskBackdrop.hidden = false;
  await refreshOccDeskModal();
}

export async function refreshOccDeskModal(): Promise<void> {
  const dom = getDom();
  dom.occDeskBody.innerHTML = `<div class="empty-state">加载 OCC 多航班席位队列...</div>`;
  try {
    const [{ releases }, timelineResp] = await Promise.all([
      listReleasesApi(50),
      fetchFleetTimelineApi(80).catch(() => ({ ok: false, airline_id: "DEFAULT", flights: [] as FleetTimelineFlight[] })),
    ]);
    const counts = buildOccDeskSummaryCounts(releases);
    const timelineFlights = timelineResp.flights || [];
    const ganttFlights = mapTimelineToGanttFlights(timelineFlights);

    const alertFlights = ganttFlights.filter((f) => f.decision === "NO-GO" || f.decision === "CAUTION");
    const alertBanner =
      alertFlights.length > 0
        ? `<div style="background:rgba(239,68,68,0.12);border:1px solid rgba(239,68,68,0.45);border-radius:6px;padding:8px 12px;margin-bottom:12px;font-size:12px;color:#fecaca"><strong>⚠ 异常驱动告警队列 (${alertFlights.length})：</strong> ${alertFlights
            .map((a) => `${esc(a.flightNo)} [${esc(a.decision)}]`)
            .join(" · ")}</div>`
        : `<div style="background:rgba(16,185,129,0.10);border:1px solid rgba(16,185,129,0.35);border-radius:6px;padding:8px 12px;margin-bottom:12px;font-size:12px;color:#a7f3d0"><strong>✓ 异常驱动告警队列清零：</strong> 当前数据库活跃归档无待处理 NO-GO / CAUTION 告警（共 ${timelineFlights.length} 班真实归档）。</div>`;

    const timelineById = new Map(timelineFlights.map((tf) => [tf.release_id, tf]));
    const releaseRows =
      releases.length === 0
        ? `<tr><td colspan="7" style="text-align:center;color:var(--ink-3);padding:16px">暂无归档放行单 — 可在下方预设航班席位批量解算或打开任意航班归档。</td></tr>`
        : releases
            .map((r) => {
              const lc = String((r as unknown as Record<string, unknown>).lifecycle_state || r.status || "PLANNED");
              const reg = String((r as unknown as Record<string, unknown>).aircraft_reg || "-");
              const tf = timelineById.get(r.release_id);
              const depRwy = tf?.dep_runway ? `/${tf.dep_runway}` : "";
              const destRwy = tf?.dest_runway ? `/${tf.dest_runway}` : "";
              const stdStr =
                tf && Number.isFinite(tf.std_utc_hr)
                  ? ` · STD ${String(Math.floor(tf.std_utc_hr)).padStart(2, "0")}:${String(
                      Math.round((tf.std_utc_hr % 1) * 60) % 60
                    ).padStart(2, "0")}Z`
                  : "";
              return `
                <tr>
                  <td><strong>${esc(r.flight_no)}</strong> <span class="mono-chip">v${r.version}</span></td>
                  <td>${esc(r.dep_icao)}${esc(depRwy)} → ${esc(r.dest_icao)}${esc(destRwy)}<span style="color:var(--ink-3);font-size:10.5px">${esc(stdStr)}</span></td>
                  <td>${esc(reg)}</td>
                  <td><span class="verdict-chip ${esc(r.decision)}">${esc(r.decision)}</span></td>
                  <td><span class="mono-chip">${esc(lc)}</span></td>
                  <td><span class="mono-chip">${esc(r.status)}</span></td>
                  <td>
                    <button type="button" class="btn btn-secondary btn-occ-signoff" data-rid="${esc(r.release_id)}" style="height:24px;padding:0 8px;font-size:11px">双签 / EFB</button>
                  </td>
                </tr>
              `;
            })
            .join("");

    const presetRows = state.workflows
      .map((wf) => {
        const b = _batchSummary[wf.id];
        const statusCell = b
          ? `<span class="verdict-chip ${esc(b.decision)}">${esc(b.decision)}</span> <span class="mono-chip">${b.ms}ms #${esc(b.hash.slice(0, 6))}</span>`
          : `<span class="mono-chip">STANDBY</span>`;
        return `
          <tr>
            <td><strong>${esc(wf.name)}</strong></td>
            <td style="color:var(--ink-2);font-size:11.5px">${esc(wf.description)}</td>
            <td>${statusCell}</td>
            <td>
              <button type="button" class="btn btn-primary btn-occ-load" data-wfid="${esc(wf.id)}" style="height:24px;padding:0 10px;font-size:11px">进入画布</button>
            </td>
          </tr>
        `;
      })
      .join("");

    dom.occDeskBody.innerHTML = `
      <div style="display:grid;grid-template-columns:repeat(4,1fr);gap:10px;margin-bottom:12px">
        <div style="background:var(--bg-2);border:1px solid var(--line-1);border-radius:6px;padding:10px 12px;display:flex;flex-direction:column;gap:4px"><span style="font-size:11px;color:var(--ink-3)">归档放行单</span><span style="font-size:18px;font-weight:700;font-family:var(--mono)">${counts.total}</span></div>
        <div style="background:var(--bg-2);border:1px solid var(--line-1);border-radius:6px;padding:10px 12px;display:flex;flex-direction:column;gap:4px"><span style="font-size:11px;color:var(--ink-3)">GO / CAUTION</span><span style="font-size:18px;font-weight:700;font-family:var(--mono);color:var(--ok)">${counts.go} / ${counts.caution}</span></div>
        <div style="background:var(--bg-2);border:1px solid var(--line-1);border-radius:6px;padding:10px 12px;display:flex;flex-direction:column;gap:4px"><span style="font-size:11px;color:var(--ink-3)">NO-GO 拦截</span><span style="font-size:18px;font-weight:700;font-family:var(--mono);color:var(--err)">${counts.nogo}</span></div>
        <div style="background:var(--bg-2);border:1px solid var(--line-1);border-radius:6px;padding:10px 12px;display:flex;flex-direction:column;gap:4px"><span style="font-size:11px;color:var(--ink-3)">已完成双签</span><span style="font-size:18px;font-weight:700;font-family:var(--mono);color:var(--accent)">${counts.jointReleased}</span></div>
      </div>

      ${alertBanner}

      <div class="ofp-section" style="margin-bottom:14px">
        <div class="ofp-section-head">
          <h4>OCC 机队运行甘特图 (24H UTC Fleet Gantt · Database Release Ledger)</h4>
        </div>
        ${renderOccFleetGanttSvg(ganttFlights)}
      </div>

      ${renderBlastRadiusPanel()}

      <div class="ofp-section">
        <div class="ofp-section-head">
          <h4>OCC 归档放行与运行队列 (Active Releases &amp; Lifecycle)</h4>
        </div>
        <div class="ofp-table-wrap">
          <table class="ofp-table">
            <thead>
              <tr><th>航班 / 版本</th><th>航段</th><th>机号</th><th>放行结论</th><th>运行态</th><th>双签状态</th><th>操作</th></tr>
            </thead>
            <tbody>${releaseRows}</tbody>
          </table>
        </div>
      </div>

      <div class="ofp-section" style="margin-top:14px">
        <div class="ofp-section-head" style="display:flex;justify-content:space-between;align-items:center">
          <h4>预设机队签派队列 (Preset Fleet Scenarios)</h4>
          <button type="button" id="btn-occ-batch-run" class="btn btn-primary" style="height:26px;padding:0 12px;font-size:11.5px">批量解算全部预设航班</button>
        </div>
        <div class="ofp-table-wrap">
          <table class="ofp-table">
            <thead>
              <tr><th>场景名称</th><th>业务说明</th><th>最新批量解算结论</th><th>操作</th></tr>
            </thead>
            <tbody>${presetRows}</tbody>
          </table>
        </div>
      </div>
    `;

    dom.occDeskBody.querySelectorAll<HTMLButtonElement>(".btn-occ-signoff").forEach((btn) => {
      btn.addEventListener("click", () => {
        const rid = btn.dataset.rid;
        if (!rid || !_callbacks) return;
        dom.occDeskBackdrop.hidden = true;
        void _callbacks.onOpenReleaseSignoff(rid);
      });
    });

    dom.occDeskBody.querySelectorAll<HTMLButtonElement>(".btn-occ-load").forEach((btn) => {
      btn.addEventListener("click", () => {
        const wfid = btn.dataset.wfid;
        if (!wfid || !_callbacks) return;
        dom.occDeskBackdrop.hidden = true;
        dom.workflowSelect.value = wfid;
        void _callbacks.onLoadPreset(wfid);
      });
    });

    const blastBtn = dom.occDeskBody.querySelector<HTMLButtonElement>("#btn-run-blast");
    blastBtn?.addEventListener("click", async () => {
      const airport_icao = ((dom.occDeskBody.querySelector<HTMLInputElement>("#blast-apt")?.value) || "").trim().toUpperCase();
      const runway_ident = ((dom.occDeskBody.querySelector<HTMLInputElement>("#blast-rwy")?.value) || "").trim().toUpperCase();
      const aircraft_reg = ((dom.occDeskBody.querySelector<HTMLInputElement>("#blast-reg")?.value) || "").trim().toUpperCase();
      _lastBlastQuery = { airport_icao, runway_ident, aircraft_reg };
      blastBtn.disabled = true;
      blastBtn.textContent = "评估中...";
      try {
        _lastBlastResult = await computeBlastRadiusApi(_lastBlastQuery);
        toast(`爆炸半径评估完成：${_lastBlastResult.impacted_count} 班受影响`, _lastBlastResult.impacted_count > 0 ? "info" : "success");
        await refreshOccDeskModal();
      } catch (err) {
        toast(`爆炸半径评估失败: ${err instanceof Error ? err.message : String(err)}`, "error");
        blastBtn.disabled = false;
        blastBtn.textContent = "评估影响航班";
      }
    });

    const batchBtn = dom.occDeskBody.querySelector<HTMLButtonElement>("#btn-occ-batch-run");
    batchBtn?.addEventListener("click", async () => {
      batchBtn.disabled = true;
      batchBtn.textContent = "批量解算中...";
      try {
        for (const wfItem of state.workflows) {
          const wfDef = await fetchWorkflowById(wfItem.id);
          const res = await executeWorkflowApi(wfDef, false, false);
          const gate = Object.values(res.results || {}).find((r) => r.node_type === "ReleaseGate");
          const decision = String(gate?.ui?.decision || "OK");
          _batchSummary[wfItem.id] = {
            decision,
            ms: res.telemetry?.total_ms || 0,
            hash: res.telemetry?.audit_hash || "",
          };
        }
        toast(`OCC 席位已完成 ${state.workflows.length} 个航班场景批量解算`, "success");
        await refreshOccDeskModal();
      } catch (err) {
        toast(`批量解算失败: ${err instanceof Error ? err.message : String(err)}`, "error");
        batchBtn.disabled = false;
        batchBtn.textContent = "批量解算全部预设航班";
      }
    });
  } catch (err) {
    dom.occDeskBody.innerHTML = `<div class="empty-state">加载失败：${esc(err instanceof Error ? err.message : String(err))}</div>`;
  }
}

