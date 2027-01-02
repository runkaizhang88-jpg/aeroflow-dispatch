/* ==========================================================================
   AeroFlow Dispatch Studio v3.0 — Versioned Releases, Ed25519 PKI Dual Sign-Off,
   Chief Dispatcher Audited Overrides & In-Flight Flight Following Monitor
   ========================================================================== */

import {
  applyDcsLmcApi,
  flightFollowingApi,
  getReleaseApi,
  ingestAcarsOooiApi,
  listAuditEventsApi,
  listReleasesApi,
  overrideReleaseCheckApi,
  signoffReleaseApi,
} from "./api";
import { esc, getDom, shortUtc, state, toast } from "./state";
import type {
  AuditEventRecord,
  FlightFollowingReport,
  PersistedReleaseFull,
  PersistedReleaseSummary,
  SignoffRecord,
  WorkflowDefinition,
} from "./types";

const OVERRIDABLE_CHECKS = new Set(["SIG-AIR", "NTM-ILS", "NTM-AMB", "WND-LIM"]);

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
  body.innerHTML = `<div class="insp-card" style="color:var(--ink-3)">正在从持久化存储加载归档与 PKI 证书状态...</div>`;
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
          <div style="font-size:11.5px;color:var(--ink-3)">请在运行工作流后打开「OFP / 航图」并点击「归档放行单」，即可在此执行 X.509/RFC 3161 非对称双签、DCS LMC 修订与 ACARS OOOI / Flight Following 监控。</div>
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

function signoffChip(status: string, expired?: boolean): string {
  if (expired) return `<span class="tag-chip danger">EXPIRED (121.687)</span>`;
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
      const amendTag = r.amendment_seq ? ` <span class="tag-chip" style="font-size:9px">AMD#${r.amendment_seq}</span>` : "";
      return `
        <button type="button" class="rel-list-item ${active}" data-rid="${esc(r.release_id)}">
          <div class="rel-item-top">
            <span class="rel-item-flt">${esc(r.flight_no)} <span class="mono-chip">v${r.version}</span>${amendTag}</span>
            <span class="verdict-chip ${esc(r.decision)}" style="font-size:9.5px;padding:1px 5px">${esc(r.decision)}</span>
          </div>
          <div class="rel-item-mid">
            <span>${esc(r.dep_icao)} → ${esc(r.dest_icao)}</span>
            ${signoffChip(r.status, r.is_expired)}
          </div>
          <div class="rel-item-bot">
            <span>#${esc(r.audit_hash.slice(0, 8))} · ${esc(r.lifecycle_state || "PLANNED")}</span>
            <span>${esc(shortUtc(r.created_at_utc))}</span>
          </div>
        </button>
      `;
    })
    .join("");

  const dispSign = selected.signoffs.find((s) => s.role === "DISPATCHER") || null;
  const captSign = selected.signoffs.find((s) => s.role === "CAPTAIN") || null;
  const isNoGo = selected.decision === "NO-GO";
  const isExpired = Boolean(selected.is_expired);

  const canDispSign =
    !isNoGo && !isExpired && !dispSign && (role === "ADMIN" || role === "CHIEF_DISPATCHER" || role === "DISPATCHER");
  const canCaptSign =
    !isNoGo && !isExpired && Boolean(dispSign) && !captSign && (role === "ADMIN" || role === "CAPTAIN");
  const canChiefOverride = role === "ADMIN" || role === "CHIEF_DISPATCHER";

  const renderSignedCard = (title: string, rec: SignoffRecord) => {
    const pkiOk = rec.pki_verified === true;
    const ocsp = rec.pki_verification?.ocsp_status || "GOOD";
    const sm2Valid = rec.pki_verification?.sm2_valid ?? (Boolean(rec.sm2_signature_hex) ? true : undefined);
    const sm3Digest = rec.sm3_digest || rec.pki_verification?.sm3_digest || "";
    const pkiBadge = pkiOk
      ? `<span class="tag-chip ok pki-badge">X.509 + RFC 3161 VERIFIED</span>`
      : `<span class="tag-chip danger pki-badge">${ocsp === "REVOKED" ? "CERT REVOKED (CRL/OCSP)" : "PKI UNVERIFIED"}</span>`;
    const gmBadge =
      sm2Valid === true
        ? `<span class="tag-chip ok gm-dual" style="margin-left:4px">GM/T SM2+SM3</span>`
        : sm2Valid === false
        ? `<span class="tag-chip danger" style="margin-left:4px">SM2 FAILED</span>`
        : "";
    return `
      <div class="signoff-card is-signed">
        <div class="signoff-card-head">
          <strong>${esc(title)}</strong>
          <span>${pkiBadge}${gmBadge}</span>
        </div>
        <div class="strip-row"><span>SIGNER</span><span>${esc(rec.signer_name)} (${esc(rec.license_no)})</span></div>
        <div class="strip-row"><span>SIGNED UTC</span><span>${esc(rec.signed_at_utc)}</span></div>
        <div class="strip-row"><span>X.509 SERIAL / OCSP</span><span class="mono-chip">${esc((rec.cert_serial_hex || rec.key_fingerprint || "-").slice(0, 12))} · ${esc(ocsp)}</span></div>
        <div class="strip-row"><span>RFC 3161 TSA</span><span title="${esc(rec.tsa_token_sha256 || "")}">${esc(rec.tsa_mode || "TSA")}:${esc((rec.tsa_token_sha256 || rec.signature_sha256).slice(0, 12))}…</span></div>
        ${sm3Digest ? `<div class="strip-row"><span>GM/T SM3 DIGEST</span><span class="mono-chip" title="${esc(sm3Digest)}">${esc(sm3Digest.slice(0, 16))}…</span></div>` : ""}
        ${rec.remarks ? `<div class="strip-row"><span>REMARKS</span><span>${esc(rec.remarks)}</span></div>` : ""}
      </div>
    `;
  };

  const authLocked = Boolean(state.principal?.auth_required);
  const lockAttr = authLocked ? 'readonly title="服务端已启用身份强绑定：签字姓名与执照号由登录态令牌强制裁决"' : "";
  const captDefaultName =
    authLocked || role === "CAPTAIN"
      ? state.principal?.name || "CAPT. ON DUTY"
      : "CAPT. A. CHEN";
  const captDefaultLic =
    authLocked || role === "CAPTAIN"
      ? state.principal?.license_no || "CAAC-ATPL-30119"
      : "CAAC-ATPL-30119";

  const dispPanel = dispSign
    ? renderSignedCard("1. 飞行签派员签字 (DISPATCHER)", dispSign)
    : `
      <div class="signoff-card">
        <div class="signoff-card-head">
          <strong>1. 飞行签派员签字 (DISPATCHER)</strong>
          <span class="tag-chip ${isNoGo || isExpired ? "danger" : "muted"}">${isExpired ? "EXPIRED" : isNoGo ? "NO-GO BLOCKED" : "PENDING"}</span>
        </div>
        ${
          isExpired
            ? `<div style="font-size:11px;color:var(--fail)">延误超期自动作废（有效期截止 ${esc(selected.valid_until_utc)}），请重新执行并归档新版本。</div>`
            : isNoGo
            ? `<div style="font-size:11px;color:var(--fail)">CCAR-121 强阻断：NO-GO 放行单不可执行签派签字。</div>`
            : canDispSign
            ? `
              <div class="signoff-form" data-role="DISPATCHER">
                <div class="signoff-inputs">
                  <input class="field-input" id="disp-name" placeholder="签派员姓名" value="${esc(state.principal?.name || "DISPATCHER ON DUTY")}" ${lockAttr} />
                  <input class="field-input" id="disp-lic" placeholder="签派员执照号" value="${esc(state.principal?.license_no || "CAAC-FD-88201")}" ${lockAttr} />
                </div>
                <input class="field-input" id="disp-rem" placeholder="放行批注（可选）" value="CCAR-121 DISPATCH RELEASE VERIFIED" />
                <button type="button" class="btn btn-primary" id="btn-sign-disp">X.509 + RFC 3161 签派员签字</button>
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
          <span class="tag-chip ${isNoGo || isExpired ? "danger" : dispSign ? "live" : "muted"}">${isExpired ? "EXPIRED" : isNoGo ? "NO-GO BLOCKED" : dispSign ? "AWAITING PIC" : "WAITING DISP"}</span>
        </div>
        ${
          isExpired
            ? `<div style="font-size:11px;color:var(--fail)">放行单已超期作废。</div>`
            : isNoGo
            ? `<div style="font-size:11px;color:var(--fail)">NO-GO 放行单禁止机长联合签字。</div>`
            : !dispSign
            ? `<div style="font-size:11px;color:var(--ink-3)">CCAR-121.663 顺序锁：须先完成飞行签派员 X.509 签字，方可开放机长联合签字。</div>`
            : canCaptSign
            ? `
              <div class="signoff-form" data-role="CAPTAIN">
                <div class="signoff-inputs">
                  <input class="field-input" id="capt-name" placeholder="责任机长姓名" value="${esc(captDefaultName)}" ${lockAttr} />
                  <input class="field-input" id="capt-lic" placeholder="航线运输执照号 (ATPL)" value="${esc(captDefaultLic)}" ${lockAttr} />
                </div>
                <input class="field-input" id="capt-rem" placeholder="机长接受放行批注（可选）" value="PIC CONCURS WITH JOINT DISPATCH RELEASE" />
                <button type="button" class="btn btn-primary" id="btn-sign-capt">X.509 + RFC 3161 机长联合签字</button>
              </div>
            `
            : `<div style="font-size:11px;color:var(--ink-3)">当前 RBAC 角色 (${esc(role)}) 无权执行机长签字（职责分离）。</div>`
        }
      </div>
    `;

  const ofp = selected.ofp_release;
  const overridableFails = (ofp.checks || []).filter(
    (c) => c.status === "FAIL" && OVERRIDABLE_CHECKS.has(c.code)
  );
  const existingOverrides = selected.overrides || [];

  const overrideSection =
    (overridableFails.length > 0 && canChiefOverride) || existingOverrides.length > 0
      ? `
        <div class="override-box">
          <div class="insp-card-head" style="margin-bottom:6px">Chief Dispatcher Audited Override (Feed / Advisory / Ambiguous NOTAM — X.509 + RFC 3161)</div>
          ${existingOverrides
            .map(
              (o) => `
              <div class="strip-row">
                <span><span class="tag-chip">${esc(o.check_code)}</span> ${esc(o.approver_name)} (${esc(o.license_no)})</span>
                <span>${esc(o.justification)}</span>
              </div>`
            )
            .join("")}
          ${
            overridableFails.length > 0 && canChiefOverride
              ? `
                <div class="override-form">
                  <select id="ovr-check" class="field-input" style="max-width:150px">
                    ${overridableFails.map((c) => `<option value="${esc(c.code)}">${esc(c.code)}</option>`).join("")}
                  </select>
                  <input id="ovr-reason" class="field-input" placeholder="输入人工核对原始报文后的详细豁免理由（至少10字）..." />
                  <button type="button" class="btn btn-secondary" id="btn-submit-override">主任签派豁免</button>
                </div>`
              : ""
          }
        </div>
      `
      : "";

  const navFixes = (ofp.navlog || []).filter((lg) => lg.phase !== "DEP").map((lg) => lg.fix);
  const defaultFix = navFixes[Math.floor(navFixes.length / 2)] || ofp.dest_icao;
  const midLeg = (ofp.navlog || []).find((lg) => lg.fix === defaultFix);
  const defaultEfob = midLeg ? midLeg.efob_kg : Math.round(ofp.block_fuel_kg * 0.5);
  const ffReports: FlightFollowingReport[] = selected.flight_following || [];
  const ffRows = ffReports
    .map((r) => {
      const cls = r.status_flag === "NOMINAL" ? "ok" : r.status_flag === "BURN_EXCEEDING_PLAN" ? "" : "danger";
      return `
        <tr>
          <td>${esc(shortUtc(r.reported_at_utc))}</td>
          <td><strong>${esc(r.fix_ident)}</strong></td>
          <td>FL${r.actual_fl}</td>
          <td>${r.actual_efob_kg} / ${r.planned_efob_kg} kg</td>
          <td style="color:${r.fuel_delta_kg >= 0 ? "var(--go)" : "var(--warn)"}"><strong>${r.fuel_delta_kg >= 0 ? "+" : ""}${r.fuel_delta_kg} kg</strong></td>
          <td><span class="tag-chip ${cls}">${esc(r.redispatch_decision)}</span></td>
        </tr>`;
    })
    .join("");

  const ffPanel = `
    <div class="ff-panel">
      <div class="insp-card-head" style="margin-bottom:6px">OCC Closed-Loop Bus · DCS LMC · ACARS OOOI · In-Flight Flight Following</div>
      <div class="ff-form" style="margin-bottom:8px">
        <span class="tag-chip live">STATE: ${esc(selected.lifecycle_state || "PLANNED")}</span>
        <button type="button" class="btn btn-secondary btn-oooi" data-oooi="OUT">ACARS OUT</button>
        <button type="button" class="btn btn-secondary btn-oooi" data-oooi="OFF">ACARS OFF</button>
        <button type="button" class="btn btn-secondary btn-oooi" data-oooi="ON">ACARS ON</button>
        <button type="button" class="btn btn-secondary btn-oooi" data-oooi="IN">ACARS IN</button>
        <input id="lmc-cargo" class="field-input" type="number" style="max-width:115px" value="650" placeholder="LMC kg" />
        <button type="button" class="btn btn-secondary" id="btn-apply-lmc">DCS LMC 修订</button>
      </div>
      <div class="ff-form">
        <select id="ff-fix" class="field-input" style="max-width:120px">
          ${(navFixes.length ? navFixes : [ofp.dest_icao]).map((f) => `<option value="${esc(f)}" ${f === defaultFix ? "selected" : ""}>${esc(f)}</option>`).join("")}
        </select>
        <input id="ff-fl" class="field-input" type="number" style="max-width:95px" value="${ofp.effective_fl}" placeholder="FL" />
        <input id="ff-efob" class="field-input" type="number" style="max-width:120px" value="${defaultEfob}" placeholder="实际 EFOB kg" />
        <input id="ff-notes" class="field-input" placeholder="空中位置报告 / 备降修正备注 (可选)" value="ACARS POS REPORT" />
        <button type="button" class="btn btn-secondary" id="btn-submit-ff">上报位置/油量</button>
      </div>
      ${
        ffRows
          ? `<div class="table-scroll" style="margin-top:8px">
              <table class="prov-table">
                <thead><tr><th>UTC</th><th>FIX</th><th>ACT FL</th><th>ACT / PLAN EFOB</th><th>DELTA</th><th>DECISION</th></tr></thead>
                <tbody>${ffRows}</tbody>
              </table>
            </div>`
          : `<div style="font-size:11px;color:var(--ink-3);margin-top:6px">暂无空中位置报告。支持上报 ACARS OOOI、DCS 最后分钟业载修正（触发 Amended Release）及空中 EFOB 监控。</div>`
      }
    </div>
  `;

  body.innerHTML = `
    <div class="rel-split">
      <div class="rel-list-col">${listItems}</div>
      <div class="rel-detail-col">
        <div class="rel-detail-head">
          <div>
            <div style="display:flex;align-items:center;gap:8px;flex-wrap:wrap">
              <strong style="font-size:14px">${esc(selected.flight_no)} · Version ${selected.version}${selected.amendment_seq ? ` (AMD #${selected.amendment_seq})` : ""}</strong>
              <span class="verdict-chip ${esc(selected.decision)}">${esc(selected.decision)}</span>
              ${signoffChip(selected.status, selected.is_expired)}
              ${selected.pki_all_verified === true ? `<span class="tag-chip ok pki-badge">X.509 + RFC 3161 VERIFIED</span>` : ""}
            </div>
            <div style="font-family:var(--mono);font-size:10.5px;color:var(--ink-3);margin-top:3px">
              ID: ${esc(selected.release_id)} · AUDIT #${esc(selected.audit_hash)} · VALID UNTIL ${esc(shortUtc(selected.valid_until_utc))}
            </div>
          </div>
          <button type="button" class="btn btn-secondary" id="btn-replay-release">加载到画布复现</button>
        </div>

        <div class="summary-strip" style="grid-template-columns:repeat(4,1fr)">
          <div class="summary-box"><div class="kpi-k">ROUTE</div><div class="kpi-v">${esc(selected.dep_icao)} → ${esc(selected.dest_icao)}</div></div>
          <div class="summary-box"><div class="kpi-k">AIRCRAFT</div><div class="kpi-v">${esc(ofp.aircraft_code)}</div></div>
          <div class="summary-box"><div class="kpi-k">BLOCK / TRIP</div><div class="kpi-v">${ofp.block_fuel_kg} / ${ofp.trip_fuel_kg} kg</div></div>
          <div class="summary-box"><div class="kpi-k">CRUISE / EET</div><div class="kpi-v">${esc(ofp.flight_level_label || `FL${ofp.effective_fl}`)} · ${ofp.eet_min}m</div></div>
        </div>

        ${overrideSection}

        <div class="insp-card-head" style="margin-top:2px">CCAR-121.663 Non-Repudiable X.509 CA + CRL/OCSP + RFC 3161 Dual Sign-Off Ledger</div>
        <div class="signoff-grid">
          ${dispPanel}
          ${captPanel}
        </div>

        ${
          (selected.lmc_amendments || []).length > 0
            ? `
            <div class="override-box" style="margin-top:10px">
              <div class="insp-card-head" style="margin-bottom:6px">Immutable Post-Signoff DCS LMC Ledger (Original Signed OFP Unmodified)</div>
              ${(selected.lmc_amendments || [])
                .map(
                  (m) => `
                  <div class="strip-row">
                    <span>
                      <span class="mono-chip">${esc(m.lmc_id)}</span>
                      ΔPAX ${m.pax_delta >= 0 ? "+" : ""}${m.pax_delta} · ΔCARGO ${m.cargo_delta_kg >= 0 ? "+" : ""}${m.cargo_delta_kg}kg · ΔZFW ${m.zfw_delta_kg >= 0 ? "+" : ""}${m.zfw_delta_kg}kg (TOW ${Math.round(m.new_tow_kg)}kg)
                    </span>
                    <span>
                      ${m.pic_reack_required ? `<span class="tag-chip danger">PIC RE-ACK REQUIRED</span>` : `<span class="tag-chip ok">IN-ENVELOPE</span>`}
                      <span style="font-size:10px;color:var(--ink-3);margin-left:6px">${esc(shortUtc(m.created_at_utc))}</span>
                    </span>
                  </div>`
                )
                .join("")}
            </div>`
            : ""
        }

        ${ffPanel}
      </div>
    </div>
  `;

  body.querySelectorAll<HTMLButtonElement>(".rel-list-item").forEach((btn) => {
    btn.addEventListener("click", async () => {
      const rid = btn.dataset.rid;
      if (!rid || rid === state.selectedReleaseId) return;
      state.selectedReleaseId = rid;
      await refreshReleasesModal();
    });
  });

  document.getElementById("btn-replay-release")?.addEventListener("click", async () => {
    getDom().releasesBackdrop.hidden = true;
    await _cb.onReplayWorkflow(selected.workflow);
    toast(`已复现归档版本 ${selected.flight_no} v${selected.version}`, "success");
  });

  document.getElementById("btn-submit-override")?.addEventListener("click", async () => {
    const code = (document.getElementById("ovr-check") as HTMLSelectElement)?.value;
    const reason = (document.getElementById("ovr-reason") as HTMLInputElement)?.value.trim();
    try {
      await overrideReleaseCheckApi(selected.release_id, {
        check_code: code,
        justification: reason,
      });
      toast(`已对 ${code} 签发 X.509 + RFC 3161 主任签派留痕豁免`, "success");
      await refreshReleasesModal();
    } catch (err) {
      toast(err instanceof Error ? err.message : String(err), "error", 4500);
    }
  });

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
      toast("签派员 X.509 + RFC 3161 非对称签字已写入加密账本", "success");
      await refreshReleasesModal();
    } catch (err) {
      toast(err instanceof Error ? err.message : String(err), "error", 4500);
    }
  });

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
      toast("机长 X.509 + RFC 3161 联合签字完成 — JOINT_RELEASED", "success", 3600);
      await refreshReleasesModal();
    } catch (err) {
      toast(err instanceof Error ? err.message : String(err), "error", 4500);
    }
  });

  body.querySelectorAll<HTMLButtonElement>(".btn-oooi").forEach((btn) => {
    btn.addEventListener("click", async () => {
      const ev = btn.dataset.oooi as "OUT" | "OFF" | "ON" | "IN";
      try {
        const r = await ingestAcarsOooiApi({ release_id: selected.release_id, event: ev });
        toast(`ACARS ${ev} 已接收 -> 航班生命周期跃迁至 ${r.lifecycle_state}`, "success");
        await refreshReleasesModal();
      } catch (err) {
        toast(err instanceof Error ? err.message : String(err), "error", 4500);
      }
    });
  });

  document.getElementById("btn-apply-lmc")?.addEventListener("click", async () => {
    const cargoDelta = Number((document.getElementById("lmc-cargo") as HTMLInputElement)?.value || 0);
    try {
      const r = await applyDcsLmcApi({ release_id: selected.release_id, cargo_delta_kg: cargoDelta });
      if (r.amendment_triggered && r.amended_release_id) {
        state.selectedReleaseId = r.amended_release_id;
        toast(`DCS LMC Δ${r.delta_mass_kg}kg 超出阈值，已自动生成修订放行单 ${r.amended_release_id}`, "success", 4200);
      } else {
        toast(`DCS LMC Δ${r.delta_mass_kg}kg 在容差包线内，已记录`, "success");
      }
      await refreshReleasesModal();
    } catch (err) {
      toast(err instanceof Error ? err.message : String(err), "error", 4500);
    }
  });

  document.getElementById("btn-submit-ff")?.addEventListener("click", async () => {
    const fix = (document.getElementById("ff-fix") as HTMLSelectElement)?.value;
    const fl = Number((document.getElementById("ff-fl") as HTMLInputElement)?.value || ofp.effective_fl);
    const efob = Number((document.getElementById("ff-efob") as HTMLInputElement)?.value || defaultEfob);
    const notes = (document.getElementById("ff-notes") as HTMLInputElement)?.value.trim();
    try {
      await flightFollowingApi(selected.release_id, {
        fix_ident: fix,
        actual_fl: fl,
        actual_efob_kg: efob,
        notes,
      });
      toast(`已记录空中位置报告 ${fix} (EFOB ${efob} kg)`, "success");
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
      <div class="insp-card-head">Persistent Tenant-Isolated Security, PKI &amp; Operational Audit Events</div>
      <table class="prov-table">
        <thead>
          <tr><th>TIMESTAMP</th><th>EVENT</th><th>ACTOR / ROLE</th><th>RESOURCE</th><th>SUMMARY</th></tr>
        </thead>
        <tbody>${rows || `<tr><td colspan="5" style="color:var(--ink-3)">暂无审计事件</td></tr>`}</tbody>
      </table>
    </div>
  `;
}
