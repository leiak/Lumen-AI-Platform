import type { Edge } from "@xyflow/react";

/**
 * ``WorkflowExecutor._route()`` resolves a condition edge purely by string
 * equality: ``edge.get("sourceHandle", "default") == case_id`` (or the
 * literal ``"false"``). An edge whose handle is missing/unresolvable
 * therefore never reaches any branch — it silently becomes dead routing.
 * We keep such edges on the canvas (deleting them would destroy the user's
 * work) but paint them red-dashed with an inline label that says how to fix
 * it.
 *
 * Only condition edges are marked: parallel has no handle-based routing and
 * regular nodes only ever have the single ``"default"`` handle, so flagging
 * them would be noise.
 */
export const UNBOUND_CONDITION_EDGE_LABEL =
  "未绑定分支（不会按分支路由）· 请重新从 Case/false 手柄拉线";

export function markUnboundConditionEdge(
  edge: Edge,
  validHandleIds: string[]
): Edge {
  const sourceHandle = (edge as any).sourceHandle;
  if (
    typeof sourceHandle === "string" &&
    validHandleIds.includes(sourceHandle)
  ) {
    // Bound edge: return the same object so React Flow sees no change and
    // normal edges pay zero extra styling/DOM cost.
    return edge;
  }
  // Drop the stale handle (save must keep omitting it) and add the marker.
  const rest: any = { ...(edge as any) };
  delete rest.sourceHandle;
  return {
    ...rest,
    style: {
      ...(edge.style ?? {}),
      stroke: "#ff4d4f",
      strokeWidth: 2,
      strokeDasharray: "6 4",
    },
    label: UNBOUND_CONDITION_EDGE_LABEL,
    labelStyle: { fill: "#cf1322", fontSize: 11, fontWeight: 600 },
    labelShowBg: true,
    labelBgStyle: { fill: "#fff1f0", fillOpacity: 0.92 },
    labelBgPadding: [4, 2],
    data: { ...(edge.data ?? {}), unboundConditionEdge: true },
  };
}
