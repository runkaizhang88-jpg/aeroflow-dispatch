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
                    <button type="button" class="btn btn-secondary btn-occ-signoff" data-rid="${esc(r.release_id)}" style="height:24px;padding:0 8px;font-size:11px">双签 / OCC</button>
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
      <div style="display:grid;grid-template-columns:repeat(4,1fr);gap:10px;margin-bottom:14px">
        <div style="background:var(--bg-2);border:1px solid var(--line-1);border-radius:6px;padding:10px 12px;display:flex;flex-direction:column;gap:4px"><span style="font-size:11px;color:var(--ink-3)">归档放行单</span><span style="font-size:18px;font-weight:700;font-family:var(--mono)">${counts.total}</span></div>
        <div style="background:var(--bg-2);border:1px solid var(--line-1);border-radius:6px;padding:10px 12px;display:flex;flex-direction:column;gap:4px"><span style="font-size:11px;color:var(--ink-3)">GO / CAUTION</span><span style="font-size:18px;font-weight:700;font-family:var(--mono);color:var(--ok)">${counts.go} / ${counts.caution}</span></div>
        <div style="background:var(--bg-2);border:1px solid var(--line-1);border-radius:6px;padding:10px 12px;display:flex;flex-direction:column;gap:4px"><span style="font-size:11px;color:var(--ink-3)">NO-GO 拦截</span><span style="font-size:18px;font-weight:700;font-family:var(--mono);color:var(--err)">${counts.nogo}</span></div>
        <div style="background:var(--bg-2);border:1px solid var(--line-1);border-radius:6px;padding:10px 12px;display:flex;flex-direction:column;gap:4px"><span style="font-size:11px;color:var(--ink-3)">已完成双签</span><span style="font-size:18px;font-weight:700;font-family:var(--mono);color:var(--accent)">${counts.jointReleased}</span></div>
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
