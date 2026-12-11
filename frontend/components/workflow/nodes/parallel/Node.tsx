"use client";

/**
 * M30c 2.0 (2026-09-07): parallel Node.tsx.
 * Extracted from designer/page.tsx:130-138 (was inline ParallelNode const).
 *
 * M30c 3.0: source handles now carry the branch ``id`` from
 * ``config.parallel.branches``. Routing note: the backend parallel node
 * (``lumen_core/workflow/nodes/parallel.py``) never sets
 * ``edge_source_handle``, and ``WorkflowExecutor._route()`` only filters
 * outgoing edges for ``condition`` nodes — every outgoing parallel edge
 * fires regardless. These ids therefore do not change routing today; they
 * exist so the handle a user drags from is recorded verbatim instead of
 * being lost as ``null``. Keys come from the stable ``id`` field, not
 * ``name``, because ``name`` is user-editable in the panel and renaming
 * it must not orphan saved edges.
 */
import { Fragment } from "react";
import { Card } from "antd";
import { Handle, Position } from "@xyflow/react";

interface BranchLike {
  id?: string;
  name?: string;
}

export function ParallelNode({ data }: { data: any }) {
  const branches: BranchLike[] = Array.isArray(data?.parallel?.branches)
    ? data.parallel.branches
    : [];
  const branchHandles = branches
    .filter((b) => typeof b?.id === "string" && (b.id as string).length > 0)
    .map((b) => ({ id: b.id as string, label: b.name || (b.id as string) }));
  // No configured branches (fresh node, or legacy rows without ids): keep
  // a single named handle so the node stays connectable and edges written
  // with the backend default still resolve.
  const handles =
    branchHandles.length > 0
      ? branchHandles
      : [{ id: "default", label: "default" }];

  return (
    <div style={{ position: "relative" }}>
      <Card size="small" style={{ minWidth: 150, background: "#fff0f6" }}>
        <Handle type="target" position={Position.Top} />
        <div style={{ fontWeight: "bold" }}>⚡ Parallel</div>
        <div style={{ fontSize: 12, color: "#666" }}>{data.label}</div>
      </Card>
      {handles.map((h, i) => {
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
