/* ==========================================================================
   AeroFlow Dispatch Studio — Interactive DAG Canvas, Wires & Auto-Layout
   ========================================================================== */

import { autoLayoutApi } from "./api";
import { showContextMenu } from "./context_menu";
import { renderInstrument } from "./instruments";
import { esc, getDom, safeCssColor, state, toast, uid } from "./state";
import type { WorkflowNode } from "./types";

export interface CanvasCallbacks {
  onRenderInspector: () => void;
  onScheduleAutoRun: () => void;
  onOpenOfp: (nodeId: string) => void;
}

let _callbacks: CanvasCallbacks = {
  onRenderInspector: () => {},
  onScheduleAutoRun: () => {},
  onOpenOfp: () => {},
};

export function initCanvasCallbacks(cb: CanvasCallbacks): void {
  _callbacks = cb;
}

export function screenToStage(cx: number, cy: number): { x: number; y: number } {
  const r = getDom().viewport.getBoundingClientRect();
  return {
    x: (cx - r.left - state.view.x) / state.view.zoom,
    y: (cy - r.top - state.view.y) / state.view.zoom,
  };
}

export function applyTransform(): void {
  const dom = getDom();
  dom.stage.style.transform = `translate(${state.view.x}px, ${state.view.y}px) scale(${state.view.zoom})`;
  dom.zoomReadout.textContent = `${Math.round(state.view.zoom * 100)}%`;
}

export function bezier(x1: number, y1: number, x2: number, y2: number): string {
  const dx = Math.max(Math.abs(x2 - x1) * 0.46, 52);
  return `M ${x1} ${y1} C ${x1 + dx} ${y1}, ${x2 - dx} ${y2}, ${x2} ${y2}`;
}

export function addNode(nodeType: string, customPos: { x: number; y: number } | null = null): void {
  const s = state.schemas[nodeType];
  if (!s) return;
  let pos = customPos;
  if (!pos) {
    const r = getDom().viewport.getBoundingClientRect();
    const c = screenToStage(r.left + r.width / 2, r.top + r.height / 2);
    pos = { x: Math.round(c.x - 134), y: Math.round(c.y - 80) };
  }
  const defaults: Record<string, unknown> = {};
  for (const p of s.params || []) defaults[p.name] = p.default;
  const node: WorkflowNode = { id: uid("n"), type: nodeType, position: pos, params: defaults };
  state.workflow.nodes.push(node);
  state.selectedNodeId = node.id;
  renderNodes();
  requestAnimationFrame(() => {
    renderEdges();
    _callbacks.onRenderInspector();
  });
}

export function duplicateNode(nodeId: string): void {
  const orig = state.workflow.nodes.find((n) => n.id === nodeId);
  if (!orig) return;
  const clone: WorkflowNode = {
    id: uid("n"),
    type: orig.type,
    position: { x: Math.round(orig.position.x + 36), y: Math.round(orig.position.y + 36) },
    params: JSON.parse(JSON.stringify(orig.params || {})),
  };
  state.workflow.nodes.push(clone);
  state.selectedNodeId = clone.id;
  renderNodes();
  requestAnimationFrame(() => {
    renderEdges();
    _callbacks.onRenderInspector();
  });
  toast(`已复制节点 ${state.schemas[orig.type]?.title || orig.type}`, "info", 1800);
}

export function disconnectNodeEdges(nodeId: string): void {
  const before = state.workflow.edges.length;
  state.workflow.edges = state.workflow.edges.filter((e) => e.source !== nodeId && e.target !== nodeId);
  if (state.workflow.edges.length !== before) {
    renderEdges();
    toast("已断开该节点全部连线", "info", 1600);
  }
}

export function removeNode(nodeId: string): void {
  state.workflow.nodes = state.workflow.nodes.filter((n) => n.id !== nodeId);
  state.workflow.edges = state.workflow.edges.filter((e) => e.source !== nodeId && e.target !== nodeId);
  delete state.results[nodeId];
  if (state.selectedNodeId === nodeId) state.selectedNodeId = null;
  renderNodes();
  requestAnimationFrame(() => {
    renderEdges();
    _callbacks.onRenderInspector();
  });
}

export function setNodeLiveStatus(
  nodeId: string,
  liveState: "running" | "executed" | "cached" | "error",
  label?: string
): void {
  const card = getDom().nodesLayer.querySelector<HTMLElement>(`.node-card[data-node-id="${CSS.escape(nodeId)}"]`);
  if (!card) return;
  card.classList.toggle("is-running", liveState === "running");
  const chip = card.querySelector<HTMLElement>(".exec-chip");
  if (!chip) return;
  chip.className = `exec-chip ${liveState}`;
  if (liveState === "running") {
    chip.textContent = label || "RUN...";
  } else if (liveState === "cached") {
    chip.textContent = "CACHE";
  } else if (liveState === "error") {
    chip.textContent = "ERR";
  } else {
    chip.textContent = label || "OK";
  }
}

export function syncSelectionHighlight(): void {
  getDom()
    .nodesLayer.querySelectorAll<HTMLElement>(".node-card")
    .forEach((el) => {
      el.classList.toggle("is-selected", el.dataset.nodeId === state.selectedNodeId);
    });
}

export function renderNodes(): void {
  const layer = getDom().nodesLayer;
  layer.innerHTML = "";
  for (const node of state.workflow.nodes) {
    const el = buildNodeElement(node);
    if (el) layer.appendChild(el);
  }
}

function buildNodeElement(node: WorkflowNode): HTMLDivElement | null {
  const schema = state.schemas[node.type];
  if (!schema) return null;
  const res = state.results[node.id];

  const card = document.createElement("div");
  card.className = "node-card";
  card.dataset.nodeId = node.id;
  if (
    schema.widget &&
    [
      "route_map",
      "fuel_bar",
      "cg_envelope",
      "compliance_matrix",
      "scenario_diff",
      "rwy_perf_panel",
      "flight_watch_panel",
      "divert_panel",
    ].includes(schema.widget)
  ) {
    card.classList.add("is-instrument");
  }
  if (state.selectedNodeId === node.id) card.classList.add("is-selected");
  const provStatus = res?.provenance?.status || "";
  const badData = ["INVALID", "EXPIRED", "UNAVAILABLE"].includes(provStatus);
  if (res?.ui?.decision === "NO-GO" || badData) card.classList.add("is-nogo");

  card.style.left = `${node.position.x}px`;
  card.style.top = `${node.position.y}px`;

  card.addEventListener("mousedown", () => {
    if (state.selectedNodeId !== node.id) {
      state.selectedNodeId = node.id;
      syncSelectionHighlight();
      _callbacks.onRenderInspector();
    }
  });
  card.addEventListener("contextmenu", (e) => {
    e.preventDefault();
    e.stopPropagation();
    state.selectedNodeId = node.id;
    syncSelectionHighlight();
    _callbacks.onRenderInspector();
    showContextMenu(e.clientX, e.clientY, [
      { label: `复制节点 · ${schema.title}`, shortcut: "Dup", onSelect: () => duplicateNode(node.id) },
      { label: "断开该节点全部连线", onSelect: () => disconnectNodeEdges(node.id) },
      { label: "删除节点", shortcut: "Del", danger: true, dividerBefore: true, onSelect: () => removeNode(node.id) },
    ]);
  });

  // 1. Header
  const head = document.createElement("div");
  head.className = "node-head";
  const execHtml = !res
    ? `<span class="exec-chip idle">IDLE</span>`
    : res.cache_hit
    ? `<span class="exec-chip cached" title="Unchanged subgraph resolved from provenance-aware hash cache">CACHE</span>`
    : `<span class="exec-chip executed">${res.duration_ms}ms</span>`;

  head.innerHTML = `
    <div class="node-head-left">
      ${schema.is_modifier ? `<span class="tag-mod">MOD</span>` : ""}
      <span class="node-title">${esc(schema.title)}</span>
    </div>
    <div class="node-head-right">
      ${execHtml}
      <button type="button" class="node-close" title="删除节点">×</button>
    </div>
  `;
  head.querySelector(".node-close")?.addEventListener("click", (e) => {
    e.stopPropagation();
    removeNode(node.id);
  });
  head.addEventListener("mousedown", (e) => {
    if ((e.target as HTMLElement).closest(".node-close")) return;
    e.stopPropagation();
    state.selectedNodeId = node.id;
    syncSelectionHighlight();
    _callbacks.onRenderInspector();
    const pt = screenToStage(e.clientX, e.clientY);
    state.draggingNode = {
      nodeId: node.id,
      el: card,
      ox: pt.x - node.position.x,
      oy: pt.y - node.position.y,
    };
  });
  card.appendChild(head);

  // 2. Typed I/O Ports
  if (schema.inputs.length || schema.outputs.length) {
    const ports = document.createElement("div");
    ports.className = "node-ports";

    const inCol = document.createElement("div");
    inCol.className = "port-col in";
    for (const p of schema.inputs) {
      const meta = state.socketTypes[p.type] || { color: "#64748b", label_zh: p.type };
      const dotColor = safeCssColor(meta.color, "#64748b");
      const row = document.createElement("div");
      row.className = "port-row in";
      row.innerHTML = `
        <span class="port-dot" data-nid="${esc(node.id)}" data-port="${esc(p.name)}" data-type="${esc(p.type)}" data-dir="in" style="background:${dotColor}" title="${esc(p.label)} (${esc(p.type)})"></span>
        <span class="port-name">${esc(p.label)}${p.optional ? "?" : ""}</span>
      `;
      const dot = row.querySelector<HTMLElement>(".port-dot");
      dot?.addEventListener("mouseup", (ev) => finishWire(ev, node.id, p.name, p.type));
      dot?.addEventListener("dblclick", (ev) => {
        ev.stopPropagation();
        disconnectInput(node.id, p.name);
      });
      inCol.appendChild(row);
    }

    const outCol = document.createElement("div");
    outCol.className = "port-col out";
    for (const p of schema.outputs) {
      const meta = state.socketTypes[p.type] || { color: "#64748b", label_zh: p.type };
      const dotColor = safeCssColor(meta.color, "#64748b");
      const row = document.createElement("div");
      row.className = "port-row out";
      row.innerHTML = `
        <span class="port-dot" data-nid="${esc(node.id)}" data-port="${esc(p.name)}" data-type="${esc(p.type)}" data-dir="out" style="background:${dotColor}" title="Drag to connect · ${esc(p.type)}"></span>
        <span class="port-name">${esc(p.label)}</span>
      `;
      row.querySelector<HTMLElement>(".port-dot")?.addEventListener("mousedown", (ev) =>
        startWire(ev, node.id, p.name, p.type, dotColor)
      );
      outCol.appendChild(row);
    }

    ports.appendChild(inCol);
    ports.appendChild(outCol);
    card.appendChild(ports);
  }

  // 3. Inline Quick Toggle for Modifier nodes (e.g., MEL)
  if (schema.is_modifier) {
    const bar = document.createElement("div");
    bar.className = "mod-quick-bar";
    const enabled = Boolean(node.params?.enabled ?? true);
    const melId = String(node.params?.mel_id || "NONE");
    bar.innerHTML = `
      <span class="mod-quick-label">${esc(melId)}</span>
      <label class="switch" title="启用/旁路此构型修正">
        <input type="checkbox" ${enabled ? "checked" : ""} />
        <span class="switch-track"></span>
      </label>
    `;
    const chk = bar.querySelector<HTMLInputElement>("input");
    chk?.addEventListener("mousedown", (e) => e.stopPropagation());
    chk?.addEventListener("change", () => {
      if (!node.params) node.params = {};
      node.params.enabled = chk.checked;
      if (state.selectedNodeId === node.id) _callbacks.onRenderInspector();
      _callbacks.onScheduleAutoRun();
    });
    card.appendChild(bar);
  }

  // 4. Compact KPI Strip
  if (res?.kpi && res.kpi.length > 0) {
    const kpi = document.createElement("div");
    kpi.className = "kpi-grid";
    kpi.innerHTML = res.kpi
      .map((item) => `<div class="kpi-cell"><div class="kpi-k">${esc(item.k)}</div><div class="kpi-v">${esc(item.v)}</div></div>`)
      .join("");
    card.appendChild(kpi);
  }

  // 5. Miniature Precision Aviation Instrument
  if (res?.ui && schema.widget) {
    const inst = document.createElement("div");
    inst.className = "node-instrument";
    inst.appendChild(renderInstrument(schema.widget, res.ui, node.id, { onOpenOfp: _callbacks.onOpenOfp }));
    card.appendChild(inst);
  }

  // 6. Footer Summary
  const foot = document.createElement("div");
  foot.className = "node-foot";
  foot.textContent = res ? res.summary : schema.subtitle;
  foot.title = foot.textContent;
  card.appendChild(foot);

  return card;
}

/* -------------------- Bezier Wires -------------------- */

function portCoords(nid: string, port: string, dir: "in" | "out"): { x: number; y: number } | null {
  const dom = getDom();
  const sel = `.port-dot[data-nid="${CSS.escape(nid)}"][data-port="${CSS.escape(port)}"][data-dir="${dir}"]`;
  const dot = dom.nodesLayer.querySelector<HTMLElement>(sel);
  if (!dot) return null;
  const dr = dot.getBoundingClientRect();
  const sr = dom.stage.getBoundingClientRect();
  return {
    x: (dr.left + dr.width / 2 - sr.left) / state.view.zoom,
    y: (dr.top + dr.height / 2 - sr.top) / state.view.zoom,
  };
}

export function renderEdges(): void {
  const dom = getDom();
  dom.edgesGroup.innerHTML = "";
  for (const e of state.workflow.edges) {
    const p1 = portCoords(e.source, e.source_port, "out");
    const p2 = portCoords(e.target, e.target_port, "in");
    if (!p1 || !p2) continue;

    const sn = state.workflow.nodes.find((n) => n.id === e.source);
    const ss = sn ? state.schemas[sn.type] : null;
    const pm = ss?.outputs?.find((p) => p.name === e.source_port);
    const color = (pm ? state.socketTypes[pm.type]?.color : null) || "#64748b";
    const d = bezier(p1.x, p1.y, p2.x, p2.y);

    const g = document.createElementNS("http://www.w3.org/2000/svg", "g");
    const hit = document.createElementNS("http://www.w3.org/2000/svg", "path");
    hit.setAttribute("class", "edge-hit");
    hit.setAttribute("d", d);
    const path = document.createElementNS("http://www.w3.org/2000/svg", "path");
    path.setAttribute("class", "edge-path");
    path.setAttribute("d", d);
    path.setAttribute("stroke", color);

    const onDel = (ev: MouseEvent) => {
      ev.stopPropagation();
      state.workflow.edges = state.workflow.edges.filter((x) => x.id !== e.id);
      renderEdges();
    };
    hit.addEventListener("click", onDel);
    path.addEventListener("click", onDel);
    g.appendChild(hit);
    g.appendChild(path);
    dom.edgesGroup.appendChild(g);
  }
}

function startWire(ev: MouseEvent, nid: string, port: string, type: string, color: string): void {
  ev.stopPropagation();
  const p = portCoords(nid, port, "out");
  if (!p) return;
  state.connecting = { nid, port, type, color, sx: p.x, sy: p.y };
  const dom = getDom();
  dom.tempWire.setAttribute("stroke", color);
  dom.nodesLayer.querySelectorAll<HTMLElement>('.port-dot[data-dir="in"]').forEach((dot) => {
    const ok = dot.dataset.type === type && dot.dataset.nid !== nid;
    dot.classList.toggle("compatible", ok);
    dot.classList.toggle("incompatible", !ok);
  });
}

function finishWire(ev: MouseEvent, targetId: string, targetPort: string, targetType: string): void {
  if (!state.connecting) return;
  ev.stopPropagation();
  const c = state.connecting;
  clearWire();
  if (c.nid === targetId) return;
  if (c.type !== targetType) {
    toast(`Type mismatch: ${c.type} -> ${targetType}`, "error");
    return;
  }
  state.workflow.edges = state.workflow.edges.filter(
    (e) => !(e.target === targetId && e.target_port === targetPort)
  );
  state.workflow.edges.push({
    id: uid("e"),
    source: c.nid,
    source_port: c.port,
    target: targetId,
    target_port: targetPort,
  });
  renderEdges();
  _callbacks.onScheduleAutoRun();
}

function disconnectInput(targetId: string, targetPort: string): void {
  state.workflow.edges = state.workflow.edges.filter(
    (e) => !(e.target === targetId && e.target_port === targetPort)
  );
  renderEdges();
}

export function clearWire(): void {
  state.connecting = null;
  const dom = getDom();
  dom.tempWire.setAttribute("d", "");
  dom.nodesLayer
    .querySelectorAll<HTMLElement>(".port-dot")
    .forEach((d) => d.classList.remove("compatible", "incompatible"));
}

/* -------------------- Viewport Fit, Zoom & Auto Layout -------------------- */

export function fitView(): void {
  const dom = getDom();
  const cards = Array.from(dom.nodesLayer.querySelectorAll<HTMLElement>(".node-card"));
  if (!cards.length) return;
  let minX = Infinity;
  let minY = Infinity;
  let maxX = -Infinity;
  let maxY = -Infinity;
  for (const c of cards) {
    const n = state.workflow.nodes.find((x) => x.id === c.dataset.nodeId);
    if (!n) continue;
    minX = Math.min(minX, n.position.x);
    minY = Math.min(minY, n.position.y);
    maxX = Math.max(maxX, n.position.x + (c.offsetWidth || 268));
    maxY = Math.max(maxY, n.position.y + (c.offsetHeight || 200));
  }
  const r = dom.viewport.getBoundingClientRect();
  const padX = 34;
  const padTop = 52;
  const padBot = 58;
  const availW = Math.max(r.width - padX * 2, 160);
  const availH = Math.max(r.height - padTop - padBot, 160);
  const zoom = Math.min(
    0.95,
    Math.max(0.18, Math.min(availW / Math.max(maxX - minX, 1), availH / Math.max(maxY - minY, 1)))
  );
  state.view.zoom = zoom;
  state.view.x = Math.round(padX + (availW - (maxX - minX) * zoom) / 2 - minX * zoom);
  state.view.y = Math.round(padTop + (availH - (maxY - minY) * zoom) / 2 - minY * zoom);
  applyTransform();
  renderEdges();
}

export function zoomCenter(factor: number): void {
  const r = getDom().viewport.getBoundingClientRect();
  const cx = r.width / 2;
  const cy = r.height / 2;
  const nz = Math.min(1.6, Math.max(0.18, state.view.zoom * factor));
  const ratio = nz / state.view.zoom;
  state.view.x = cx - (cx - state.view.x) * ratio;
  state.view.y = cy - (cy - state.view.y) * ratio;
  state.view.zoom = nz;
  applyTransform();
}

export async function runAutoLayout(): Promise<void> {
  try {
    const positions = await autoLayoutApi(state.workflow.nodes, state.workflow.edges);
    for (const n of state.workflow.nodes) {
      if (positions[n.id]) n.position = positions[n.id];
    }
    renderNodes();
    requestAnimationFrame(() => requestAnimationFrame(fitView));
    toast("拓扑层级自动排版完成", "success", 2000);
  } catch (err) {
    toast(err instanceof Error ? err.message : String(err), "error");
  }
}
