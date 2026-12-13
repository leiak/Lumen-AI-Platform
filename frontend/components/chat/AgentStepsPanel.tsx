"use client";

import { Collapse, Spin, Tag } from "antd";
import {
  CaretRightOutlined,
  CheckCircleOutlined,
  CloseCircleOutlined,
  RobotOutlined,
  ToolOutlined,
} from "@ant-design/icons";
import type { AgentStep } from "@/types/chat";

interface AgentStepsPanelProps {
  steps: AgentStep[];
  /**
   * P0-4: why the agent loop stopped. `budget_exhausted` /
   * `no_progress` mean the turn was cut short, so the panel says so
   * instead of pretending the run finished normally.
   */
  stopReason?: string;
  truncated?: boolean;
}

/** Human label for a stop reason. */
function stopReasonLabel(reason?: string): string | null {
  if (!reason) return null;
  switch (reason) {
    case "budget_exhausted":
      return "已达工具轮次上限";
    case "no_progress":
      return "工具调用无进展";
    case "model_done":
      return null;
    default:
      return reason;
  }
}

/** Format a duration in ms as a compact human string ("820ms" / "1.4s"). */
function formatDuration(ms?: number): string | null {
  if (ms === undefined || ms === null) return null;
  if (ms < 1000) return `${ms}ms`;
  return `${(ms / 1000).toFixed(1)}s`;
}

/**
 * P1-3: 工具结果的接地校验状态 —— 只在"没过"的时候提示。
 *
 * 通过 / 跳过 / 轮数用满是正常路径,不用打扰用户;只有 fail 才值得
 * 让用户知道"这次工具结果被判不合格,agent 正在重试"。
 */
function verificationTag(
  step: AgentStep,
): { text: string; color: string; title?: string } | null {
  const v = step.verification;
  if (!v || v.verdict !== "fail") return null;
  const round = v.attempt && v.max_rounds ? `${v.attempt}/${v.max_rounds}` : "";
  const violations = Array.isArray(v.violations) ? v.violations : [];
  return {
    text: round ? `结果未通过校验(${round} 轮)` : "结果未通过校验",
    color: "orange",
    title: violations.length ? violations.join("\n") : undefined,
  };
}

/** One line in the timeline. */
function StepRow({ step }: { step: AgentStep }) {
  const duration = formatDuration(step.duration_ms);
  const verification = verificationTag(step);
  const isTool = step.kind === "tool";
  const label = isTool
    ? step.name || "工具"
    : step.name || "模型调用";

  return (
    <div
      data-testid={`agent-step-${step.kind}`}
      style={{
        display: "flex",
        alignItems: "flex-start",
        gap: 8,
        padding: "4px 0",
        fontSize: 12,
        lineHeight: 1.6,
      }}
    >
      <span style={{ color: "#999", flex: "0 0 auto", marginTop: 2 }}>
        {isTool ? <ToolOutlined /> : <RobotOutlined />}
      </span>
      <div style={{ flex: 1, minWidth: 0 }}>
        <div style={{ display: "flex", alignItems: "center", gap: 6, flexWrap: "wrap" }}>
          <span style={{ color: "#333", fontWeight: 500 }}>{label}</span>
          {step.status === "running" && <Spin size="small" />}
          {step.status === "ok" && (
            <CheckCircleOutlined style={{ color: "#52c41a" }} />
          )}
          {step.status === "error" && (
            <CloseCircleOutlined style={{ color: "#ff4d4f" }} />
          )}
          {duration && (
            <Tag style={{ margin: 0, fontSize: 11, lineHeight: "16px" }}>
              {duration}
            </Tag>
          )}
          {verification && (
            <Tag
              color={verification.color}
              title={verification.title}
              style={{ margin: 0, fontSize: 11, lineHeight: "16px" }}
            >
              {verification.text}
            </Tag>
          )}
          {!isTool && step.total_tokens !== undefined && (
            <Tag color="blue" style={{ margin: 0, fontSize: 11, lineHeight: "16px" }}>
              {step.total_tokens} tokens
            </Tag>
          )}
        </div>
        {step.args_preview && (
          <div
            style={{
              color: "#888",
              fontFamily: "monospace",
              fontSize: 11,
              marginTop: 2,
              wordBreak: "break-all",
            }}
          >
            {step.args_preview}
          </div>
        )}
        {step.result_preview && (
          <div
            style={{
              color: "#666",
              fontFamily: "monospace",
              fontSize: 11,
              marginTop: 2,
              wordBreak: "break-all",
            }}
          >
            {step.result_preview}
          </div>
        )}
        {step.error && (
          <div style={{ color: "#ff4d4f", fontSize: 11, marginTop: 2 }}>
            {step.error}
          </div>
        )}
      </div>
    </div>
  );
}

/**
 * "执行过程" panel — shows what the agent did before answering.
 *
 * P0-3: the backend streams `tool_call` / `tool_result` / `step`
 * events; they are collected on the assistant message under
 * `metadata.agent_steps` and rendered here as a collapsible timeline.
 *
 * A step still in `running` state means the tool is executing right
 * now — that's why the panel is worth showing while streaming.
 */
export function AgentStepsPanel({
  steps,
  stopReason,
  truncated,
}: AgentStepsPanelProps) {
  if (!steps || steps.length === 0) return null;
  const toolCount = steps.filter((s) => s.kind === "tool").length;
  const failed = steps.filter((s) => s.status === "error").length;
  // 还有步骤在跑(工具正在执行)→ 默认展开,让用户看见进度;
  // 全部跑完 → 收起,别把答案挤下去。
  const running = steps.some((s) => s.status === "running");
  const stopLabel = truncated ? stopReasonLabel(stopReason) : null;

  return (
    <div data-testid="agent-steps-panel" style={{ marginBottom: 8 }}>
      <Collapse
        ghost
        defaultActiveKey={running ? ["agent-steps"] : undefined}
        expandIcon={({ isActive }) => (
          <CaretRightOutlined rotate={isActive ? 90 : 0} />
        )}
        items={[
          {
            key: "agent-steps",
            // 收起时也把内容渲染进 DOM —— 便于测试与后续的复制/导出
            forceRender: true,
            label: (
              <span style={{ color: "#888", fontSize: 12 }}>
                执行过程
                {toolCount > 0 ? ` · ${toolCount} 次工具调用` : ""}
                {failed > 0 ? ` · ${failed} 步失败` : ""}
                {stopLabel ? (
                  <Tag
                    color="warning"
                    style={{ marginLeft: 6, margin: 0, fontSize: 11, lineHeight: "16px" }}
                  >
                    {stopLabel}
                  </Tag>
                ) : null}
              </span>
            ),
            children: (
              <div
                style={{
                  background: "#fafafa",
                  padding: "8px 12px",
                  borderRadius: 8,
                  border: "1px solid #f0f0f0",
                }}
              >
                {steps.map((step, idx) => (
                  <StepRow key={`${step.kind}-${step.index ?? idx}-${idx}`} step={step} />
                ))}
              </div>
            ),
          },
        ]}
      />
    </div>
  );
}
