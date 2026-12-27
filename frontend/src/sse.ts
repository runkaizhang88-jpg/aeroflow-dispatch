/* ==========================================================================
   AeroFlow Dispatch Studio v4.1 — Pure SSE Frame Parser & Quick-Search Ranker
   Zero DOM dependencies so unit tests execute cleanly under Node `node:test`.
   ========================================================================== */

import type { NodeSchema, StreamExecutionEvent } from "./types";

/**
 * Incrementally parse Server-Sent Events (`data: {...}\n\n`) chunks from a stream buffer.
 * Preserves incomplete trailing frames in `remainder` across arbitrary network chunk splits.
 */
export function parseSseChunks(buffer: string): {
  events: StreamExecutionEvent[];
  remainder: string;
} {
  const normalized = buffer.replace(/\r\n/g, "\n");
  const blocks = normalized.split("\n\n");
  const remainder = blocks.pop() ?? "";
  const events: StreamExecutionEvent[] = [];

  for (const block of blocks) {
    const dataLines: string[] = [];
    for (const rawLine of block.split("\n")) {
      if (rawLine.startsWith("data:")) {
        dataLines.push(rawLine.slice(5).trimStart());
      }
    }
    if (dataLines.length === 0) continue;
    const jsonStr = dataLines.join("\n").trim();
    if (!jsonStr) continue;
    try {
      const parsed = JSON.parse(jsonStr) as StreamExecutionEvent;
      if (parsed && typeof parsed.event === "string") {
        events.push(parsed);
      }
    } catch {
      // Ignore malformed SSE comment/heartbeat frames safely
    }
  }

  return { events, remainder };
}

/**
 * Rank dispatch node schemas for instant Tab / Ctrl+K / double-click quick search.
 * Prioritizes exact/prefix matches on `node_type` and `title`, then substring matches across metadata.
 */
export function rankNodeSchemas(schemas: NodeSchema[], query: string): NodeSchema[] {
  const q = query.trim().toLowerCase();
  if (!q) return [...schemas];
  const tokens = q.split(/\s+/).filter(Boolean);

  const scored: Array<{ score: number; schema: NodeSchema }> = [];
  for (const s of schemas) {
    const typeL = s.node_type.toLowerCase();
    const titleL = s.title.toLowerCase();
    const subL = s.subtitle.toLowerCase();
    const catL = s.category.toLowerCase();
    const hay = `${typeL} ${titleL} ${subL} ${catL} ${(s.standard_ref || "").toLowerCase()}`;

    if (!tokens.every((t) => hay.includes(t))) continue;

    let score = 0;
    if (typeL === q || titleL === q) score += 100;
    else if (typeL.startsWith(q) || titleL.startsWith(q)) score += 60;
    else if (typeL.includes(q) || titleL.includes(q)) score += 35;
    if (catL.includes(q)) score += 15;
    if (subL.includes(q)) score += 10;
    scored.push({ score, schema: s });
  }

  scored.sort((a, b) => b.score - a.score || a.schema.node_type.localeCompare(b.schema.node_type));
  return scored.map((x) => x.schema);
}
