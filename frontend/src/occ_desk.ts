/* ==========================================================================
   AeroFlow Dispatch Studio v5.0 — OCC Multi-Flight Desk
   Fleet-level queue of persisted releases & preset flights with compliance
   badges, lifecycle state, dual-sign status, batch execute & Studio jump.
   ========================================================================== */

import { executeWorkflowApi, fetchWorkflowById, listReleasesApi } from "./api";
import { esc, getDom, state, toast } from "./state";
import type { PersistedReleaseSummary } from "./types";

export interface OccDeskCallbacks {
  onLoadPreset: (wfId: string) => Promise<void>;
  onOpenReleaseSignoff: (releaseId: string) => Promise<void>;
}

let _callbacks: OccDeskCallbacks | null = null;
let _batchSummary: Record<string, { decision: string; ms: number; hash: string }> = {};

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
}

export function renderOccFleetGanttSvg(flights: OccGanttFlight[]): string {
  const w = 820;
  const rowH = 24;
  const topPad = 22;
  const leftPad = 152;
  const rightPad = 16;
  const plotW = w - leftPad - rightPad;
  const h = Math.max(82, topPad + flights.length * rowH + 10);

  const ticks: string[] = [];
  for (let hr = 0; hr <= 24; hr += 3) {
    const x = leftPad + (hr / 24) * plotW;
    ticks.push(
      `<line x1="${x.toFixed(1)}" y1="${topPad - 4}" x2="${x.toFixed(1)}" y2="${h - 6}" stroke="#233246" stroke-width="1"/>` +
        `<text x="${x.toFixed(1)}" y="13" text-anchor="middle" fill="#7c93ad" font-size="9.5" font-family="monospace">${String(hr).padStart(2, "0")}Z</text>`
    );
  }

  const rows = flights
    .map((fl, idx) => {
      const y = topPad + idx * rowH;
      const x1 = leftPad + (Math.max(0, Math.min(23.5, fl.startHourUtc)) / 24) * plotW;
      const bw = Math.max(30, (Math.min(24 - fl.startHourUtc, Math.max(1.0, fl.durationHr)) / 24) * plotW);
      const dec = (fl.decision || "STANDBY").toUpperCase();
      const fill = dec === "GO" ? "#10b981" : dec === "CAUTION" ? "#f59e0b" : dec === "NO-GO" ? "#ef4444" : "#38bdf8";
      return (
        `<text x="8" y="${y + 15}" fill="#dbe7f3" font-size="10" font-family="monospace">${esc(fl.flightNo)} ${esc(fl.route)}</text>` +
        `<rect x="${x1.toFixed(1)}" y="${y + 3}" width="${bw.toFixed(1)}" height="16" rx="4" fill="${fill}" fill-opacity="0.88"/>` +
        `<text x="${(x1 + 5).toFixed(1)}" y="${y + 14.5}" fill="#06111c" font-size="9" font-weight="700" font-family="monospace">${esc(dec)}</text>`
      );
    })
    .join("");

  return `<svg class="occ-gantt-svg" viewBox="0 0 ${w} ${h}" width="100%" style="background:#0a1320;border:1px solid var(--line-1);border-radius:6px;display:block">${ticks.join("")}${rows}</svg>`;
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
    const { releases } = await listReleasesApi(50);
    const counts = buildOccDeskSummaryCounts(releases);

    const ganttFlights: OccGanttFlight[] = state.workflows.map((wf, i) => {
      const b = _batchSummary[wf.id];
      return {
        id: wf.id,
        flightNo: `AFL${101 + i}`,
        route: wf.id.slice(0, 14),
        decision: b ? b.decision : "STANDBY",
        startHourUtc: (2 + i * 3) % 18,
        durationHr: wf.id.includes("longhaul") ? 11.5 : 2.5,
      };
    });

    const alertFlights = ganttFlights.filter((f) => f.decision === "NO-GO" || f.decision === "CAUTION");
    const alertBanner =
      alertFlights.length > 0
        ? `<div style="background:rgba(239,68,68,0.12);border:1px solid rgba(239,68,68,0.45);border-radius:6px;padding:8px 12px;margin-bottom:12px;font-size:12px;color:#fecaca"><strong>⚠ 异常驱动告警队列 (${alertFlights.length})：</strong> ${alertFlights
            .map((a) => `${esc(a.flightNo)} [${esc(a.decision)}]`)
            .join(" · ")}</div>`
        : `<div style="background:rgba(16,185,129,0.10);border:1px solid rgba(16,185,129,0.35);border-radius:6px;padding:8px 12px;margin-bottom:12px;font-size:12px;color:#a7f3d0"><strong>✓ 异常驱动告警队列清零：</strong> 当前机队无待处理 NO-GO / CAUTION 告警。</div>`;

    const releaseRows =
      releases.length === 0
        ? `<tr><td colspan="7" style="text-align:center;color:var(--ink-3);padding:16px">暂无归档放行单 — 可在下方预设航班席位批量解算或打开任意航班归档。</td></tr>`
        : releases
            .map((r) => {
              const lc = String((r as unknown as Record<string, unknown>).lifecycle_state || r.status || "PLANNED");
              const reg = String((r as unknown as Record<string, unknown>).aircraft_reg || "-");
              return `
                <tr>
                  <td><strong>${esc(r.flight_no)}</strong> <span class="mono-chip">v${r.version}</span></td>
                  <td>${esc(r.dep_icao)} → ${esc(r.dest_icao)}</td>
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
          <h4>OCC 机队运行甘特图 (24H UTC Fleet Gantt Timeline)</h4>
        </div>
        ${renderOccFleetGanttSvg(ganttFlights)}
      </div>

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
