// Round-trip guard for edge ``sourceHandle``: the designer must keep the
// handle id on load (so React Flow can resolve the edge) and send it back
// on save (so ``WorkflowExecutor._route()`` sees the value). Also covers
// the legacy case: a condition edge persisted with the backend default
// ``"default"`` cannot resolve to any branch handle, so loading must drop
// it instead of handing React Flow an id it cannot find (an unmatched
// sourceHandle makes the edge invisible on the canvas).
import { describe, expect, it, vi, beforeEach } from "vitest";
import { render, screen, fireEvent, waitFor } from "@testing-library/react";
import { ConfigProvider, App as AntdApp } from "antd";

if (typeof window !== "undefined" && typeof (window as any).ResizeObserver === "undefined") {
  (window as any).ResizeObserver = class {
    observe() {}
    unobserve() {}
    disconnect() {}
  };
  (globalThis as any).ResizeObserver = (window as any).ResizeObserver;
}

const saveSpy = vi.fn().mockResolvedValue({
  data: { code: 200, data: { updated_at: "2026-11-07T00:00:00" } },
});

// ``vi.mock`` factories are hoisted above the module body, so the fixture
// has to be hoisted too (ESM imports of the page run before plain consts).
const { definition } = vi.hoisted(() => ({
  definition: {
    nodes: [
      // validateGraph() refuses to save without an input/start node.
      { id: "in1", type: "input", config: { variables: [] }, position: { x: 0, y: -100 } },
      {
        id: "cond1",
        type: "condition",
        config: {
          label: "分支",
          cases: [
            { case_id: "case_a", logical_operator: "and", conditions: [] },
            { case_id: "case_b", logical_operator: "and", conditions: [] },
          ],
        },
        position: { x: 0, y: 0 },
      },
      { id: "llm1", type: "llm", config: { label: "LLM" }, position: { x: 0, y: 100 } },
      { id: "out1", type: "output", config: { field: "x" }, position: { x: 0, y: 200 } },
    ],
    edges: [
      // Matches a real branch handle -> must survive load + save.
      { id: "e_case", source: "cond1", target: "llm1", sourceHandle: "case_a" },
      // Executor fallback handle -> must survive load + save.
      { id: "e_false", source: "cond1", target: "out1", sourceHandle: "false" },
      // Legacy condition edge: persisted with the backend default, which no
      // condition handle carries -> dropped on load, omitted on save.
      { id: "e_legacy", source: "cond1", target: "llm1", sourceHandle: "default" },
      // Named default handle of a regular node -> must survive.
      { id: "e_plain", source: "llm1", target: "out1", sourceHandle: "default" },
    ],
  },
}));

vi.mock("@/services/workflow", () => ({
  workflowApi: {
    list: vi.fn().mockResolvedValue({
      data: {
        code: 200,
        data: [{ id: 1, name: "handle-roundtrip", definition }],
        total: 1,
      },
    }),
    get: vi.fn().mockResolvedValue({
      data: { code: 200, data: { id: 1, name: "handle-roundtrip", definition } },
    }),
    saveDesigner: (...args: any[]) => saveSpy(...args),
    run: vi.fn(),
  },
}));

vi.mock("next/navigation", () => ({
  useSearchParams: () => ({ get: (k: string) => (k === "id" ? "1" : null) }),
}));

import WorkflowDesignerPage from "@/app/dashboard/workflow/designer/page";
import {
  markUnboundConditionEdge,
  UNBOUND_CONDITION_EDGE_LABEL,
} from "@/app/dashboard/workflow/designer/hooks/edgeHandles";

function TestWrapper({ children }: { children: React.ReactNode }) {
  return (
    <ConfigProvider>
      <AntdApp>{children}</AntdApp>
    </ConfigProvider>
  );
}

describe("designer edge sourceHandle round-trip", () => {
  beforeEach(() => {
    saveSpy.mockClear();
  });

  it("keeps resolvable handles and drops stale ones across load -> save", async () => {
    render(
      <TestWrapper>
        <WorkflowDesignerPage />
      </TestWrapper>
    );
    // Wait until list() -> handleWorkflowSelect() populated the name input.
    await screen.findByDisplayValue("handle-roundtrip", {}, { timeout: 15000 });

    // The icon contributes to the accessible name ("save 保存").
    fireEvent.click(screen.getByRole("button", { name: /保存/ }));

    await waitFor(() => {
      expect(saveSpy).toHaveBeenCalled();
    }, { timeout: 5000 });
    const body = saveSpy.mock.calls[saveSpy.mock.calls.length - 1][1];
    const byId = new Map<string, any>(
      body.definition.edges.map((e: any) => [e.id, e] as [string, any])
    );

    expect(byId.get("e_case").sourceHandle).toBe("case_a");
    expect(byId.get("e_false").sourceHandle).toBe("false");
    expect(byId.get("e_plain").sourceHandle).toBe("default");
    // Dropped on load, therefore omitted on save (never serialized as null).
    expect("sourceHandle" in byId.get("e_legacy")).toBe(false);
    for (const edge of body.definition.edges) {
      expect(edge.sourceHandle === null).toBe(false);
    }
  }, 30000);
});

describe("unbound condition edge marker", () => {
  const validIds = ["case_a", "case_b", "false"];

  it("marks an edge whose case was deleted and strips the stale handle", () => {
    const marked = markUnboundConditionEdge(
      { id: "e_stale", source: "cond1", target: "llm1", sourceHandle: "case_deleted" },
      validIds
    );
    expect(marked.label).toBe(UNBOUND_CONDITION_EDGE_LABEL);
    expect((marked.style as any).stroke).toBe("#ff4d4f");
    expect((marked.style as any).strokeDasharray).toBe("6 4");
    // Persistence semantics stay unchanged: the dead handle is not sent.
    expect("sourceHandle" in marked).toBe(false);
    expect((marked.data as any).unboundConditionEdge).toBe(true);
  });

  it("marks an edge that never carried a handle", () => {
    const marked = markUnboundConditionEdge(
      { id: "e_nohandle", source: "cond1", target: "llm1" },
      validIds
    );
    expect(marked.label).toBe(UNBOUND_CONDITION_EDGE_LABEL);
    expect((marked.data as any).unboundConditionEdge).toBe(true);
  });

  it("leaves resolvable edges untouched (same object, no label/style)", () => {
    const bound: any = { id: "e_case", source: "cond1", target: "llm1", sourceHandle: "case_a" };
    expect(markUnboundConditionEdge(bound, validIds)).toBe(bound);
    expect(bound.label).toBeUndefined();
    expect(bound.style).toBeUndefined();

    const fallback: any = { id: "e_false", source: "cond1", target: "llm1", sourceHandle: "false" };
    expect(markUnboundConditionEdge(fallback, validIds)).toBe(fallback);
    expect(fallback.label).toBeUndefined();
  });
});
