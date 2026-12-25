/* ==========================================================================
   AeroFlow Dispatch Studio — Right Tabbed Inspector (Params, Telemetry, Spec)
   ========================================================================== */

import { renderEdges, renderNodes } from "./canvas";
import { esc, getDom, state } from "./state";
import type { ComplianceCheck, NodeParamSchema, WorkflowNode } from "./types";

export function renderInspector(onScheduleAutoRun: () => void): void {
  const dom = getDom();
  const node = state.workflow.nodes.find((n) => n.id === state.selectedNodeId);
  const schema = node ? state.schemas[node.type] : null;
  if (!node || !schema) {
    dom.inspTitle.textContent = "未选中节点";
    dom.inspSub.textContent = "点击画布节点查看参数与遥测";
    dom.inspectorContent.innerHTML = `<div class="insp-card" style="color:var(--ink-3)">在画布中点击任意节点以配置参数、查看结构化输出或检视工程规范。</div>`;
    return;
  }

  const res = state.results[node.id];
  dom.inspTitle.textContent = schema.title;
  dom.inspSub.textContent = `${schema.subtitle} · ${schema.standard_ref}`;
  dom.inspectorContent.innerHTML = "";

  if (state.inspectorTab === "params") {
    if (!schema.params || schema.params.length === 0) {
      dom.inspectorContent.innerHTML = `<div class="insp-card" style="color:var(--ink-3)">该节点无可配置参数。</div>`;
      return;
    }
    for (const p of schema.params) {
      const val = node.params?.[p.name] ?? p.default;
      dom.inspectorContent.appendChild(buildInspectorControl(node, p, val, onScheduleAutoRun));
    }
    return;
  }

  if (state.inspectorTab === "telemetry") {
    if (!res) {
      dom.inspectorContent.innerHTML = `<div class="insp-card" style="color:var(--ink-3)">尚未执行工作流。</div>`;
      return;
    }
    const metaCard = document.createElement("div");
    metaCard.className = "insp-card";
    metaCard.innerHTML = `
      <div class="insp-card-head">Execution Profile</div>
      <div class="strip-row"><span>STATUS</span><span>${esc(res.status)}</span></div>
      <div class="strip-row"><span>LATENCY</span><span>${res.duration_ms} ms</span></div>
      <div class="strip-row"><span>DIGEST</span><span>#${esc(res.signature)}</span></div>
    `;
    dom.inspectorContent.appendChild(metaCard);

    if (res.provenance) {
      const p = res.provenance;
      const ok = ["OK", "VALID"].includes(p.status);
      const provCard = document.createElement("div");
      provCard.className = "insp-card";
      provCard.innerHTML = `
        <div class="insp-card-head">Data Provenance &amp; Version</div>
        <div class="strip-row"><span>PROVIDER</span><span class="strip-val" title="${esc(p.provider)}">${esc(p.provider)}</span></div>
        <div class="strip-row"><span>MODE</span><span class="strip-val">${esc(p.mode)}</span></div>
        <div class="strip-row"><span>STATUS</span><span class="tag-chip ${ok ? "ok" : "danger"}">${esc(p.status)}</span></div>
        ${p.observed_at_utc ? `<div class="strip-row"><span>OBSERVED</span><span class="strip-val" title="${esc(p.observed_at_utc)}">${esc(p.observed_at_utc)}</span></div>` : ""}
        ${p.fetched_at_utc ? `<div class="strip-row"><span>FETCHED</span><span class="strip-val" title="${esc(p.fetched_at_utc)}">${esc(p.fetched_at_utc)}</span></div>` : ""}
        <div class="strip-row"><span>VERSION</span><span class="strip-val" title="${esc(p.dataset_version || "-")}">${esc(p.dataset_version || "-")}</span></div>
        <div class="strip-row"><span>SHA256</span><span class="strip-val" title="${esc(p.content_sha256 || "-")}">${esc(p.content_sha256 || "-")}</span></div>
      `;
      dom.inspectorContent.appendChild(provCard);
    }

    if (res.node_type === "ReleaseGate" && Array.isArray(res.ui?.checks)) {
      const checks = res.ui.checks as ComplianceCheck[];
      const listCard = document.createElement("div");
      listCard.className = "insp-card";
      listCard.innerHTML =
        `<div class="insp-card-head">Compliance Audit Checks (${checks.length})</div>` +
        checks
          .map(
            (c) => `
          <div style="padding:5px 0;border-bottom:1px solid var(--line-1)">
            <div style="display:flex;justify-content:space-between;font-weight:600;font-size:11px;color:${c.status === "FAIL" ? "var(--fail)" : c.status === "WARN" ? "var(--warn)" : "var(--go)"}">
              <span>${esc(c.code)} · ${esc(c.title)}</span><span>${esc(c.status)}</span>
            </div>
            <div style="font-size:11px;color:var(--ink-2);margin-top:2px">${esc(c.detail)}</div>
          </div>
        `
          )
          .join("");
      dom.inspectorContent.appendChild(listCard);
    }

    const rawCard = document.createElement("div");
    rawCard.className = "insp-card";
    rawCard.innerHTML = `
      <div class="insp-card-head">Typed Output Payload</div>
      <pre class="json-box">${esc(JSON.stringify(res.outputs, null, 2))}</pre>
    `;
    dom.inspectorContent.appendChild(rawCard);
    return;
  }

  // Spec tab
  const notes = (schema.spec_notes || []).map((n) => `<li>${esc(n)}</li>`).join("");
  dom.inspectorContent.innerHTML = `
    <div class="insp-card">
      <div class="insp-card-head">Standard Reference</div>
      <div style="font-weight:600;color:var(--accent-hi);margin-bottom:5px">${esc(schema.standard_ref)}</div>
      <div style="color:var(--ink-2);font-size:11.5px">${esc(schema.description)}</div>
    </div>
    <div class="insp-card">
      <div class="insp-card-head">Engineering Model</div>
      <ol class="spec-list">${notes}</ol>
    </div>
    <div class="insp-card">
      <div class="insp-card-head">Plugin Module Path</div>
      <div class="code-path">${esc(schema.source_path || "-")}</div>
    </div>
  `;
}

function buildInspectorControl(
  node: WorkflowNode,
  p: NodeParamSchema,
  val: unknown,
  onScheduleAutoRun: () => void
): HTMLElement {
  const wrap = document.createElement("div");
  wrap.className = p.type === "boolean" ? "prop-group inline" : "prop-group";
  wrap.innerHTML = `<label class="prop-label"><span>${esc(p.label)}</span>${p.unit ? `<span class="prop-unit">${esc(p.unit)}</span>` : ""}</label>`;

  const setVal = (v: unknown) => {
    if (!node.params) node.params = {};
    node.params[p.name] = v;
    if (node.type === "MELDeviation") renderNodes();
    requestAnimationFrame(renderEdges);
    onScheduleAutoRun();
  };

  if (p.type === "boolean") {
    const sw = document.createElement("label");
    sw.className = "switch";
    const inp = document.createElement("input");
    inp.type = "checkbox";
    inp.checked = Boolean(val);
    inp.addEventListener("change", () => setVal(inp.checked));
    sw.appendChild(inp);
    sw.appendChild(Object.assign(document.createElement("span"), { className: "switch-track" }));
    wrap.appendChild(sw);
    return wrap;
  }

  if (p.type === "select") {
    const sel = document.createElement("select");
    sel.className = "field-select";
    for (const opt of p.options || []) {
      const o = document.createElement("option");
      o.value = opt.value;
      o.textContent = opt.label;
      if (String(opt.value) === String(val)) o.selected = true;
      sel.appendChild(o);
    }
    sel.addEventListener("change", () => setVal(sel.value));
    wrap.appendChild(sel);
    return wrap;
  }

  if (p.type === "textarea") {
    const ta = document.createElement("textarea");
    ta.className = "field-textarea";
    ta.value = String(val ?? "");
    ta.addEventListener("input", () => setVal(ta.value));
    wrap.appendChild(ta);
    return wrap;
  }

  const inp = document.createElement("input");
  inp.className = "field-input";
  inp.type = p.type === "number" ? "number" : "text";
  if (p.type === "number") {
    if (p.min !== undefined) inp.min = String(p.min);
    if (p.max !== undefined) inp.max = String(p.max);
    if (p.step !== undefined) inp.step = String(p.step);
  }
  inp.value = String(val ?? "");
  inp.addEventListener("input", () => {
    if (p.type === "number") {
      const parsed = parseFloat(inp.value);
      if (Number.isNaN(parsed)) return;
      setVal(parsed);
    } else {
      setVal(inp.value);
    }
  });
  wrap.appendChild(inp);
  return wrap;
}
