// frontend/components/agent-team/CheckpointPanel.tsx
// Time-travel panel listing LangGraph checkpoints of an agent-team run.
//
// 展示型组件:左边列出 checkpoint(新 → 旧),右边显示选中 checkpoint 的完整
// state 快照,用于「看看这一步当时图里存了什么」。
//
// 约定:
//   - 纯展示,不发请求;选中动作通过 onSelect 抛给父组件去拉快照。
//   - 时间格式化用原生 Date.toLocaleString() —— 避免为了一个时间戳引入
//     dayjs 依赖问题(项目里虽有 dayjs,但这里没必要)。

"use client";

import { Empty, List, Spin, Typography } from "antd";
import type { CheckpointSummary } from "@/types/agent_team_run";

export interface CheckpointPanelProps {
  /** checkpoint 列表,按传入顺序展示(新 → 旧)。 */
  checkpoints: CheckpointSummary[];
  loading?: boolean;
  /** 当前选中的 checkpoint_id。 */
  selectedId?: string | null;
  /** 点击某一项时回调。 */
  onSelect?: (checkpointId: string) => void;
  /** 选中 checkpoint 的完整 state 快照。 */
  snapshot?: Record<string, any> | null;
  snapshotLoading?: boolean;
}

/** 创建时间 —— 后端给 ISO 字符串;解析失败就原样显示。 */
function formatTime(value?: string | null): string {
  if (!value) return "-";
  const d = new Date(value);
  if (Number.isNaN(d.getTime())) return value;
  return d.toLocaleString();
}

/**
 * Checkpoint 时间旅行面板。
 *
 * 左侧列表点击 → onSelect(checkpoint_id);右侧渲染父组件传回来的快照。
 * 快照可能很大,所以用 <pre> + maxHeight + overflow auto,而不是直接展开成树。
 */
export function CheckpointPanel({
  checkpoints,
  loading,
  selectedId,
  onSelect,
  snapshot,
  snapshotLoading,
}: CheckpointPanelProps) {
  const isEmpty = !checkpoints || checkpoints.length === 0;

  return (
    <div style={{ display: "flex", gap: 16, alignItems: "flex-start" }}>
      <div style={{ flex: "0 0 44%", minWidth: 0 }}>
        {isEmpty && loading ? (
          <div style={{ textAlign: "center", padding: "24px 0" }}>
            <Spin tip="加载中…" />
          </div>
        ) : (
          <List
            size="small"
            bordered
            dataSource={checkpoints ?? []}
            pagination={false}
            locale={{
              emptyText: <Empty description="暂无 checkpoint" />,
            }}
            renderItem={(item) => {
              const selected = item.checkpoint_id === selectedId;
              const nextNodes = item.next_nodes ?? [];
              return (
                <List.Item
                  key={item.checkpoint_id}
                  onClick={() => onSelect?.(item.checkpoint_id)}
                  style={{
                    cursor: onSelect ? "pointer" : "default",
                    padding: "8px 12px",
                    background: selected ? "#e6f4ff" : undefined,
                    borderLeft: selected
                      ? "3px solid #1677ff"
                      : "3px solid transparent",
                  }}
                >
                  <div style={{ width: "100%" }}>
                    <div
                      style={{
                        display: "flex",
                        alignItems: "center",
                        gap: 6,
                        flexWrap: "wrap",
                      }}
                    >
                      <Typography.Text strong>
                        第 {item.step} 步
                      </Typography.Text>
                      {item.source && (
                        <Typography.Text
                          type="secondary"
                          style={{ fontSize: 12 }}
                        >
                          {item.source}
                        </Typography.Text>
                      )}
                    </div>
                    <div
                      style={{
                        color: "#888",
                        fontSize: 12,
                        marginTop: 2,
                        wordBreak: "break-all",
                      }}
                    >
                      接下来要跑{" "}
                      {nextNodes.length ? nextNodes.join(", ") : "—(已结束)"}
                    </div>
                    <div style={{ color: "#bbb", fontSize: 11, marginTop: 2 }}>
                      {formatTime(item.created_at)}
                    </div>
                  </div>
                </List.Item>
              );
            }}
          />
        )}
      </div>

      <div style={{ flex: 1, minWidth: 0 }}>
        <Typography.Text strong>State 快照</Typography.Text>
        {snapshotLoading ? (
          <div style={{ textAlign: "center", padding: "32px 0" }}>
            <Spin tip="加载中…" />
          </div>
        ) : snapshot && Object.keys(snapshot).length > 0 ? (
          <pre
            style={{
              whiteSpace: "pre-wrap",
              wordBreak: "break-word",
              background: "#fafafa",
              padding: 8,
              borderRadius: 4,
              border: "1px solid #f0f0f0",
              fontSize: 12,
              marginTop: 6,
              maxHeight: 480,
              overflow: "auto",
              fontFamily:
                "ui-monospace, SFMono-Regular, Menlo, Consolas, monospace",
            }}
          >
            {JSON.stringify(snapshot, null, 2)}
          </pre>
        ) : (
          <div
            style={{
              color: "#999",
              fontSize: 12,
              padding: "24px 0",
              textAlign: "center",
            }}
          >
            选择左侧 checkpoint 查看快照
          </div>
        )}
      </div>
    </div>
  );
}
