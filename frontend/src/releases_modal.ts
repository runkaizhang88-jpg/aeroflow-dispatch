/* ==========================================================================
   AeroFlow Dispatch Studio — Versioned Releases & CCAR-121.663 Dual Sign-Off
   ========================================================================== */

import {
  getReleaseApi,
  listAuditEventsApi,
  listReleasesApi,
  signoffReleaseApi,
} from "./api";
import { esc, getDom, shortUtc, state, toast } from "./state";
import type {
  AuditEventRecord,
  PersistedReleaseFull,
  PersistedReleaseSummary,
  SignoffRecord,
  WorkflowDefinition,
} from "./types";

export interface ReleasesModalCallbacks {
  onReplayWorkflow: (wf: WorkflowDefinition) => Promise<void>;
}

let _cb: ReleasesModalCallbacks = {
  onReplayWorkflow: async () => {},
};

let _cachedReleases: PersistedReleaseSummary[] = [];

export function initReleasesModalCallbacks(cb: ReleasesModalCallbacks): void {
  _cb = cb;
}

export async function openReleasesModal(selectReleaseId: string | null = null): Promise<void> {
  if (selectReleaseId) {
    state.selectedReleaseId = selectReleaseId;
    state.releasesViewTab = "releases";
  }
  getDom().releasesBackdrop.hidden = false;
  syncReleaseTabButtons();
  await refreshReleasesModal();
}

export function syncReleaseTabButtons(): void {
  document.querySelectorAll<HTMLElement>(".rel-tab").forEach((b) => {
    b.classList.toggle("is-active", b.dataset.relTab === state.releasesViewTab);
  });
}

export async function refreshReleasesModal(): Promise<void> {
  const body = getDom().releasesModalBody;
  body.innerHTML = `<div class="insp-card" style="color:var(--ink-3)">正在从 SQLite WAL 持久层加载数据...</div>`;
  try {
    if (state.releasesViewTab === "audit") {
      const resp = await listAuditEventsApi(100);
      renderAuditLogView(resp.events || []);
      return;
    }
    const resp = await listReleasesApi(50);
    _cachedReleases = resp.releases || [];
    if (!_cachedReleases.length) {
      state.selectedReleaseId = null;
      body.innerHTML = `
        <div class="insp-card" style="padding:20px;text-align:center;color:var(--ink-2)">
          <div style="font-weight:600;margin-bottom:6px">尚无已归档的 OFP 放行版本</div>
          <div style="font-size:11.5px;color:var(--ink-3)">请在运行工作流后打开「OFP / 审计」并点击「归档放行单」，即可在此执行版本追溯与签派员/机长共同责任双签（CCAR-121.663）。</div>
        </div>
      `;
      return;
    }
    if (!state.selectedReleaseId || !_cachedReleases.some((r) => r.release_id === state.selectedReleaseId)) {
      state.selectedReleaseId = _cachedReleases[0].release_id;
    }
    const fullResp = await getReleaseApi(state.selectedReleaseId);
    renderReleasesSplitView(_cachedReleases, fullResp.release);
  } catch (err) {
    body.innerHTML = `<div class="insp-card" style="color:var(--fail)">加载失败: ${esc(err instanceof Error ? err.message : String(err))}</div>`;
  }
}

function signoffChip(status: string): string {
  if (status === "JOINT_RELEASED") return `<span class="tag-chip ok">JOINT RELEASED</span>`;
  if (status === "DISPATCHER_SIGNED") return `<span class="tag-chip live">DISP SIGNED</span>`;
  return `<span class="tag-chip muted">DRAFT</span>`;
}

function renderReleasesSplitView(
  list: PersistedReleaseSummary[],
  selected: PersistedReleaseFull
): void {
  const body = getDom().releasesModalBody;
  const role = state.principal?.role || "ADMIN";

  const listItems = list
    .map((r) => {
      const active = r.release_id === selected.release_id ? "is-active" : "";
      return `
        <button type="button" class="rel-list-item ${active}" data-rid="${esc(r.release_id)}">
          <div class="rel-item-top">
            <span class="rel-item-flt">${esc(r.flight_no)} <span class="mono-chip">v${r.version}</span></span>
            <span class="verdict-chip ${esc(r.decision)}" style="font-size:9.5px;padding:1px 5px">${esc(r.decision)}</span>
          </div>
          <div class="rel-item-mid">
            <span>${esc(r.dep_icao)} → ${esc(r.dest_icao)}</span>
            ${signoffChip(r.status)}
          </div>
          <div class="rel-item-bot">
            <span>#${esc(r.audit_hash.slice(0, 8))}</span>
            <span>${esc(shortUtc(r.created_at_utc))}</span>
          </div>
        </button>
      `;
    })
    .join("");

  const dispSign = selected.signoffs.find((s) => s.role === "DISPATCHER") || null;
  const captSign = selected.signoffs.find((s) => s.role === "CAPTAIN") || null;
  const isNoGo = selected.decision === "NO-GO";

  const canDispSign = !isNoGo && !dispSign && (role === "ADMIN" || role === "DISPATCHER");
  const canCaptSign = !isNoGo && Boolean(dispSign) && !captSign && (role === "ADMIN" || role === "CAPTAIN");

  const renderSignedCard = (title: string, rec: SignoffRecord) => `
    <div class="signoff-card is-signed">
      <div class="signoff-card-head">
        <strong>${esc(title)}</strong>
        <span class="tag-chip ok">SIGNED &amp; BOUND</span>
      </div>
      <div class="strip-row"><span>SIGNER</span><span>${esc(rec.signer_name)} (${esc(rec.license_no)})</span></div>
      <div class="strip-row"><span>SIGNED UTC</span><span>${esc(rec.signed_at_utc)}</span></div>
      <div class="strip-row"><span>AUDIT HASH</span><span>#${esc(selected.audit_hash.slice(0, 12))}</span></div>
      <div class="strip-row"><span>SIGNATURE</span><span title="${esc(rec.signature_sha256)}">sha256:${esc(rec.signature_sha256.slice(0, 16))}…</span></div>
      ${rec.remarks ? `<div class="strip-row"><span>REMARKS</span><span>${esc(rec.remarks)}</span></div>` : ""}
    </div>
  `;

  const dispPanel = dispSign
    ? renderSignedCard("1. 飞行签派员签字 (DISPATCHER)", dispSign)
    : `
      <div class="signoff-card">
        <div class="signoff-card-head">
          <strong>1. 飞行签派员签字 (DISPATCHER)</strong>
          <span class="tag-chip ${isNoGo ? "danger" : "muted"}">${isNoGo ? "NO-GO BLOCKED" : "PENDING"}</span>
        </div>
        ${
          isNoGo
            ? `<div style="font-size:11px;color:var(--fail)">CCAR-121 强阻断：NO-GO 放行单不可执行签派签字。</div>`
            : canDispSign
            ? `
              <div class="signoff-form" data-role="DISPATCHER">
                <div class="signoff-inputs">
                  <input class="field-input" id="disp-name" placeholder="签派员姓名" value="${esc(state.principal?.name || "DISPATCHER ON DUTY")}" />
                  <input class="field-input" id="disp-lic" placeholder="签派员执照号" value="${esc(state.principal?.license_no || "CAAC-FD-88201")}" />
                </div>
                <input class="field-input" id="disp-rem" placeholder="放行批注（可选）" value="CCAR-121 DISPATCH RELEASE VERIFIED" />
                <button type="button" class="btn btn-primary" id="btn-sign-disp">签派员签字放行</button>
              </div>
            `
            : `<div style="font-size:11px;color:var(--ink-3)">当前 RBAC 角色 (${esc(role)}) 无权执行签派员签字。</div>`
        }
      </div>
    `;

  const captPanel = captSign
    ? renderSignedCard("2. 责任机长共同签字 (CAPTAIN / PIC)", captSign)
    : `
      <div class="signoff-card">
        <div class="signoff-card-head">
          <strong>2. 责任机长共同签字 (CAPTAIN / PIC)</strong>
          <span class="tag-chip ${isNoGo ? "danger" : dispSign ? "live" : "muted"}">${isNoGo ? "NO-GO BLOCKED" : dispSign ? "AWAITING PIC" : "WAITING DISP"}</span>
        </div>
        ${
          isNoGo
            ? `<div style="font-size:11px;color:var(--fail)">NO-GO 放行单禁止机长联合签字。</div>`
            : !dispSign
            ? `<div style="font-size:11px;color:var(--ink-3)">CCAR-121.663 顺序锁：须先完成飞行签派员签字，方可开放机长共同责任签字。</div>`
            : canCaptSign
            ? `
              <div class="signoff-form" data-role="CAPTAIN">
                <div class="signoff-inputs">
                  <input class="field-input" id="capt-name" placeholder="责任机长姓名" value="CAPT. A. CHEN" />
                  <input class="field-input" id="capt-lic" placeholder="航线运输执照号 (ATPL)" value="CAAC-ATPL-30119" />
                </div>
                <input class="field-input" id="capt-rem" placeholder="机长接受放行批注（可选）" value="PIC CONCURS WITH JOINT DISPATCH RELEASE" />
                <button type="button" class="btn btn-primary" id="btn-sign-capt">机长联合签字确认</button>
              </div>
            `
            : `<div style="font-size:11px;color:var(--ink-3)">当前 RBAC 角色 (${esc(role)}) 无权执行机长签字（职责分离）。</div>`
        }
      </div>
    `;

  const ofp = selected.ofp_release;
  body.innerHTML = `
    <div class="rel-split">
      <div class="rel-list-col">${listItems}</div>
      <div class="rel-detail-col">
        <div class="rel-detail-head">
          <div>
            <div style="display:flex;align-items:center;gap:8px">
              <strong style="font-size:14px">${esc(selected.flight_no)} · Version ${selected.version}</strong>
              <span class="verdict-chip ${esc(selected.decision)}">${esc(selected.decision)}</span>
              ${signoffChip(selected.status)}
            </div>
            <div style="font-family:var(--mono);font-size:10.5px;color:var(--ink-3);margin-top:3px">
              ID: ${esc(selected.release_id)} · AUDIT #${esc(selected.audit_hash)} · CREATED ${esc(selected.created_at_utc)}
            </div>
          </div>
          <button type="button" class="btn btn-secondary" id="btn-replay-release">加载到画布复现</button>
        </div>

        <div class="summary-strip" style="grid-template-columns:repeat(4,1fr)">
          <div class="summary-box"><div class="kpi-k">ROUTE</div><div class="kpi-v">${esc(selected.dep_icao)} → ${esc(selected.dest_icao)}</div></div>
          <div class="summary-box"><div class="kpi-k">AIRCRAFT</div><div class="kpi-v">${esc(ofp.aircraft_code)}</div></div>
          <div class="summary-box"><div class="kpi-k">BLOCK / TRIP</div><div class="kpi-v">${ofp.block_fuel_kg} / ${ofp.trip_fuel_kg} kg</div></div>
          <div class="summary-box"><div class="kpi-k">CRUISE / EET</div><div class="kpi-v">FL${ofp.effective_fl} · ${ofp.eet_min}m</div></div>
        </div>

        <div class="insp-card-head" style="margin-top:4px">CCAR-121.663 Joint-Responsibility Dual Sign-Off Ledger</div>
        <div class="signoff-grid">
          ${dispPanel}
          ${captPanel}
        </div>
      </div>
    </div>
  `;

  // Bind list selection
  body.querySelectorAll<HTMLButtonElement>(".rel-list-item").forEach((btn) => {
    btn.addEventListener("click", async () => {
      const rid = btn.dataset.rid;
      if (!rid || rid === state.selectedReleaseId) return;
      state.selectedReleaseId = rid;
      await refreshReleasesModal();
    });
  });

  // Replay archived workflow onto canvas
  document.getElementById("btn-replay-release")?.addEventListener("click", async () => {
    getDom().releasesBackdrop.hidden = true;
    await _cb.onReplayWorkflow(selected.workflow);
    toast(`已复现归档版本 ${selected.flight_no} v${selected.version}`, "success");
  });

  // Dispatcher signoff
  document.getElementById("btn-sign-disp")?.addEventListener("click", async () => {
    const name = (document.getElementById("disp-name") as HTMLInputElement)?.value.trim();
    const lic = (document.getElementById("disp-lic") as HTMLInputElement)?.value.trim();
    const rem = (document.getElementById("disp-rem") as HTMLInputElement)?.value.trim();
    try {
      await signoffReleaseApi(selected.release_id, {
        role: "DISPATCHER",
        expected_audit_hash: selected.audit_hash,
        signer_name: name,
        license_no: lic,
        remarks: rem,
      });
      toast("签派员放行签字已写入加密账本", "success");
      await refreshReleasesModal();
    } catch (err) {
      toast(err instanceof Error ? err.message : String(err), "error", 4500);
    }
  });

  // Captain co-signoff
  document.getElementById("btn-sign-capt")?.addEventListener("click", async () => {
    const name = (document.getElementById("capt-name") as HTMLInputElement)?.value.trim();
    const lic = (document.getElementById("capt-lic") as HTMLInputElement)?.value.trim();
    const rem = (document.getElementById("capt-rem") as HTMLInputElement)?.value.trim();
    try {
      await signoffReleaseApi(selected.release_id, {
        role: "CAPTAIN",
        expected_audit_hash: selected.audit_hash,
        signer_name: name,
        license_no: lic,
        remarks: rem,
      });
      toast("机长共同责任双签完成 — 状态跃迁至 JOINT_RELEASED", "success", 3600);
      await refreshReleasesModal();
    } catch (err) {
      toast(err instanceof Error ? err.message : String(err), "error", 4500);
    }
  });
}

function renderAuditLogView(events: AuditEventRecord[]): void {
  const rows = events
    .map(
      (ev) => `
      <tr>
        <td>${esc(shortUtc(ev.created_at_utc))}</td>
        <td><span class="tag-chip live">${esc(ev.event_type)}</span></td>
        <td>${esc(ev.actor_id)} <span class="mono-chip">${esc(ev.actor_role)}</span></td>
        <td>${esc(ev.resource_id)}</td>
        <td class="prov-detail-cell" style="max-width:340px">${esc(ev.summary)}</td>
      </tr>
    `
    )
    .join("");
  getDom().releasesModalBody.innerHTML = `
    <div class="table-scroll">
      <div class="insp-card-head">Persistent SQLite WAL Security &amp; Operational Audit Events</div>
      <table class="prov-table">
        <thead>
          <tr><th>TIMESTAMP</th><th>EVENT</th><th>ACTOR / ROLE</th><th>RESOURCE</th><th>SUMMARY</th></tr>
        </thead>
        <tbody>${rows || `<tr><td colspan="5" style="color:var(--ink-3)">暂无审计事件</td></tr>`}</tbody>
      </table>
    </div>
  `;
}
