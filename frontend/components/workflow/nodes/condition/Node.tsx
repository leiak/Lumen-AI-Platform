"use client";

/**
 * M30c 2.0 (2026-09-07): condition Node.tsx.
 * Extracted from designer/page.tsx:112-120 (was inline ConditionNode const).
 *
 * M30c 3.0: source handles now carry ids. The backend condition node
 * (``lumen_core/workflow/nodes/condition.py``) sets
 * ``edge_source_handle`` to the matched ``case_id``, or the literal
 * ``"false"`` when no case matched; ``WorkflowExecutor._route()``
 * compares that against ``edge.get("sourceHandle", "default")``.
 * Without an ``id`` React Flow reports ``sourceHandle: null``, so
 * condition branches could never match at runtime. Ids come straight
 * from the persisted ``cases[].case_id`` and are never regenerated
 * at render time — a fresh id would orphan already-saved edges.
 */
import { Fragment } from "react";
import { Card } from "antd";
import { Handle, Position } from "@xyflow/react";

interface CaseLike {
  case_id?: string;
}

export function ConditionNode({ data }: { data: any }) {
  const cases: CaseLike[] = Array.isArray(data?.cases) ? data.cases : [];
  const handles = [
    ...cases
      .filter((c) => typeof c?.case_id === "string" && c.case_id.length > 0)
      .map((c, i) => ({ id: c.case_id as string, label: `Case ${i + 1}` })),
    // Matches ``handle = result.edge_source_handle or "false"`` in
    // ``WorkflowExecutor._route()``.
    { id: "false", label: "false" },
  ];

  return (
    <div style={{ position: "relative" }}>
      <Card size="small" style={{ minWidth: 150, background: "#fff7e6" }}>
        <Handle type="target" position={Position.Top} />
        <div style={{ fontWeight: "bold" }}>🔀 Condition</div>
        <div style={{ fontSize: 12, color: "#666" }}>{data.label}</div>
      </Card>
      {handles.map((h, i) => {
        // Spread the handles evenly so the label under each one lines
        // up with the dot the user actually drags from.
        const left = `${((i + 1) / (handles.length + 1)) * 100}%`;
        return (
          <Fragment key={h.id}>
            <Handle
              id={h.id}
              type="source"
              position={Position.Bottom}
              style={{ left }}
            />
            <div
              title={h.id}
              style={{
                position: "absolute",
                top: "100%",
                left,
                transform: "translateX(-50%)",
                fontSize: 10,
                color: "#999",
                whiteSpace: "nowrap",
                pointerEvents: "none",
              }}
            >
              {h.label}
            </div>
          </Fragment>
        );
      })}
    </div>
  );
}
