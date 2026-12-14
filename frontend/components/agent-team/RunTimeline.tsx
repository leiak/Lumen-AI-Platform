// frontend/components/agent-team/RunTimeline.tsx
// Renders the agent-team graph execution timeline from node_start / node_end events.
//
// 展示型组件:把 P2-5 的 SSE 事件(node_start / node_end)整理成一条 antd Timeline,
// 让用户在 run 详情页看到「加载上下文 → 路由决策 → 执行成员 → 聚合答案 → 落库」
// 每一步的状态与摘要。
//
// 约定:
//   - 纯展示,不发请求、不弹提示;所有错误交给父组件处理。
//   - summary(NodeEndData)的字段随图节点而变且全部可选,任何字段缺失都不能让组件崩。
//   - step 是后端图节点名,这里只做「后端英文名 → 中文标签」的展示层映射,
//     未知节点名原样显示(后端加新节点时前端不用改代码)。

"use client";

import type { ReactNode } from "react";
import { Spin, Tag, Timeline } from "antd";
import {
  CheckCircleOutlined,
  CloseCircleOutlined,
} from "@ant-design/icons";
import type { NodeEndData } from "@/types/agent_team_run";

/** 单个图节点在时间线上的状态。 */
export type RunTimelineStatus = "running" | "done" | "error";

/** 时间线上的一项 —— 一个图节点。 */
export interface RunTimelineEntry {
  /** 唯一 key(同一个节点可能多次执行,父组件负责去重)。 */
  key: string;
  /** 后端图节点名(load_context / decide_routing / run_worker / aggregate / persist)。 */
  step: string;
  status: RunTimelineStatus;
  /** node_end 事件的摘要(可选 —— 还在跑时没有)。 */
  summary?: NodeEndData;
  /** 开始时间(epoch ms)。 */
  startedAt?: number;
  /** 结束时间(epoch ms)。 */
  endedAt?: number;
}

export interface RunTimelineProps {
  entries: RunTimelineEntry[];
  loading?: boolean;
}

/** 后端图节点名 → 中文标签。未知节点名原样返回。 */
const STEP_LABELS: Record<string, string> = {
  load_context: "加载上下文",
  decide_routing: "路由决策",
  run_worker: "执行成员",
  aggregate: "聚合答案",
  persist: "落库",
};

function stepLabel(step: string): string {
  return STEP_LABELS[step] ?? step;
}

/** 截断过长文本 —— 摘要只留个大概,完整内容去别处看。 */
function truncate(text: string, max = 120): string {
  if (!text) return "";
  return text.length > max ? `${text.slice(0, max)}…` : text;
}

/**
 * 按 step 分支拼出一行摘要文本。
 *
 * 字段全是可选的 —— 后端 node_summary() 每个节点给的键都不一样,
 * 这里一律用 `?? 兜底值` 而不是直接取值,免得某个字段没下发就崩掉整个面板。
 */
function buildSummaryLine(step: string, summary: NodeEndData): string | null {
  const parts: string[] = [];

  if (step === "decide_routing") {
    parts.push(`路由策略 ${summary.policy ?? "—"}`);
    parts.push(`选中 ${summary.chosen_count ?? 0} 个成员`);
  } else if (step === "run_worker") {
    const name = summary.agent_name ?? "未知成员";
    parts.push(`${name}(成员 ${summary.member_id ?? "?"})`);
    if (summary.response_preview) {
      parts.push(truncate(summary.response_preview));
    }
  } else if (step === "aggregate") {
    const preview =
      summary.final_answer_preview ?? summary.final_answer ?? "";
    if (preview) parts.push(truncate(preview));
  } else if (step === "load_context") {
    parts.push(`会话 ${summary.conversation_id ?? "—"}`);
    parts.push(`${summary.workers_count ?? 0} 个成员`);
  } else if (step === "persist") {
    parts.push(`会话 ${summary.conversation_id ?? "—"}`);
  } else if (summary.response_preview) {
    // 未知节点:有预览就兜一个,没有就什么都不显示。
    parts.push(truncate(summary.response_preview));
  }

  return parts.length ? parts.join(" · ") : null;
}

/** 状态圆点 —— running 蓝、done 绿、error 红。 */
function statusDot(status: RunTimelineStatus): ReactNode {
  const color =
    status === "running" ? "#1677ff" : status === "done" ? "#52c41a" : "#ff4d4f";
  return (
    <span
      style={{
        display: "inline-block",
        width: 8,
        height: 8,
        borderRadius: "50%",
        background: color,
      }}
    />
  );
}

/** 状态图标 —— 放在标题旁边,比光看圆点更容易分辨。 */
function statusIcon(status: RunTimelineStatus): ReactNode {
  if (status === "running") return <Spin size="small" />;
  if (status === "done") return <CheckCircleOutlined style={{ color: "#52c41a" }} />;
  return <CloseCircleOutlined style={{ color: "#ff4d4f" }} />;
}

/** 耗时 —— 两个时间戳都在才显示。 */
function formatDuration(
  startedAt?: number,
  endedAt?: number,
): string | null {
  if (startedAt === undefined || endedAt === undefined) return null;
  const ms = endedAt - startedAt;
  if (!Number.isFinite(ms) || ms < 0) return null;
  if (ms < 1000) return `${ms}ms`;
  return `${(ms / 1000).toFixed(1)}s`;
}

/**
 * 团队 run 的图执行时间线。
 *
 * 父组件负责把 SSE 的 node_start / node_end 事件攒成 entries 传进来,
 * 这里只负责画。loading=true 时在末尾追加一个「等待中」占位项,
 * 让用户知道还有事件没到。
 */
export function RunTimeline({ entries, loading }: RunTimelineProps) {
  const items = entries.map((entry) => {
    const summaryLine = entry.summary
      ? buildSummaryLine(entry.step, entry.summary)
      : null;
    const duration = formatDuration(entry.startedAt, entry.endedAt);

    return {
      key: entry.key,
      dot: statusDot(entry.status),
      children: (
        <div style={{ paddingBottom: 4 }}>
          <div
            style={{
              display: "flex",
              alignItems: "center",
              gap: 6,
              flexWrap: "wrap",
              fontSize: 13,
            }}
          >
            <span style={{ color: "#333", fontWeight: 500 }}>
              {stepLabel(entry.step)}
            </span>
            {statusIcon(entry.status)}
            {duration && (
              <Tag
                style={{ margin: 0, fontSize: 11, lineHeight: "16px" }}
              >
                {duration}
              </Tag>
            )}
          </div>
          {summaryLine && (
            <div
              style={{
                color: "#888",
                fontSize: 12,
                marginTop: 2,
                wordBreak: "break-all",
              }}
            >
              {summaryLine}
            </div>
          )}
          {entry.summary?.error && (
            <div style={{ color: "#ff4d4f", fontSize: 12, marginTop: 2 }}>
              {entry.summary.error}
            </div>
          )}
        </div>
      ),
    };
  });

  if (loading) {
    items.push({
      key: "__pending__",
      dot: statusDot("running"),
      children: (
        <div style={{ paddingBottom: 4, fontSize: 13, color: "#999" }}>
          <SpaceInline>
            <Spin size="small" />
            <span>等待中…</span>
          </SpaceInline>
        </div>
      ),
    });
  }

  if (items.length === 0) {
    return (
      <div style={{ color: "#999", fontSize: 12, padding: "8px 0" }}>
        暂无执行节点
      </div>
    );
  }

  return <Timeline items={items} />;
}

/** 小工具:行内横向排布(避免为了一个 gap 引入 Space 的 block 样式)。 */
function SpaceInline({ children }: { children: ReactNode }) {
  return (
    <span style={{ display: "inline-flex", alignItems: "center", gap: 6 }}>
      {children}
    </span>
  );
}
