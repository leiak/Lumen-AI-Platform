// frontend/components/agent-team/RunApprovalModal.tsx
// Human-in-the-loop approval controls for agent-team runs.
//
// 展示 + 收集决策的组件:HiTL 在两个点上会中断图执行,等人类拍板 ——
//   - phase=plan :manager 给出计划(跑哪些成员 / 聚合 prompt),人可改可批可否决
//   - phase=result:各成员的产出摆在这里,人可确认聚合或否决
//
// 约定:
//   - 纯受控组件:不自己发请求,决定通过 onSubmit(action, payload) 抛给父组件。
//   - **绝不**渲染 retry_worker 按钮 —— 后端未实现,调了会拿 500(fail closed)。
//   - 不弹 message 提示:拿不到 App context 时干脆不提示,错误交给父组件处理。

"use client";

import { useEffect, useMemo, useState } from "react";
import {
  Button,
  Checkbox,
  Collapse,
  Input,
  Modal,
  Space,
  Tag,
  Typography,
} from "antd";
import type { InterruptPayload, ResumeAction } from "@/types/agent_team_run";

/** 供 phase=plan 时渲染成员勾选项用(团队成员)。 */
export interface RunApprovalWorker {
  /** member_id —— 与 payload.proposed_workers 里的 id 对应。 */
  id: number;
  name?: string | null;
  role?: string | null;
}

export interface RunApprovalModalProps {
  open: boolean;
  payload: InterruptPayload | null;
  /** 团队成员列表。给了才能渲染可勾选的成员列表。 */
  workers?: RunApprovalWorker[];
  loading?: boolean;
  onCancel: () => void;
  onSubmit: (action: ResumeAction, payload?: Record<string, any>) => void;
}

/** 成员的可读标签。 */
function workerLabel(worker: RunApprovalWorker): string {
  const name = worker.name?.trim() || `成员 ${worker.id}`;
  return worker.role ? `${name} · ${worker.role}` : name;
}

/**
 * 审批弹窗。
 *
 * payload 为 null 时整个组件渲染成 null —— 父组件可以无条件挂载它,
 * 由 payload 的有无决定要不要显示。
 */
export function RunApprovalModal({
  open,
  payload,
  workers,
  loading,
  onCancel,
  onSubmit,
}: RunApprovalModalProps) {
  // 用「内容签名」而不是对象 identity 当 effect 依赖 ——
  // 父组件每次 SSE 轮询都可能在同一份 payload 上重建对象,
  // 用 identity 会让 effect 反复重置用户的勾选。
  const payloadKey = useMemo(() => {
    if (!payload) return "";
    return JSON.stringify({
      phase: payload.phase,
      workers: payload.proposed_workers ?? [],
      prompt: payload.proposed_aggregator_prompt ?? "",
    });
  }, [payload]);

  const workersKey = useMemo(
    () => JSON.stringify((workers ?? []).map((w) => w.id)),
    [workers],
  );

  const [selectedWorkers, setSelectedWorkers] = useState<number[]>([]);
  const [aggregatorPrompt, setAggregatorPrompt] = useState<string>("");

  useEffect(() => {
    if (!payload) return;
    const proposed = payload.proposed_workers ?? [];
    // 给了 workers 就只能选 workers 里真实存在的成员(交集),
    // 没给就退回全部 proposed(只读展示)。
    const allowed = workers ? workers.map((w) => w.id) : null;
    setSelectedWorkers(
      allowed ? proposed.filter((id) => allowed.includes(id)) : proposed,
    );
    setAggregatorPrompt(payload.proposed_aggregator_prompt ?? "");
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [payloadKey, workersKey]);

  if (!payload) return null;

  const proposed = payload.proposed_workers ?? [];
  const workerOutputs = payload.worker_outputs ?? [];
  const isPlan = payload.phase === "plan";

  // 可勾选项 = workers ∩ proposed(manager 提议的人里、真实存在的成员)。
  const workerOptions = workers
    ? workers
        .filter((w) => proposed.includes(w.id))
        .map((w) => ({ value: w.id, label: workerLabel(w) }))
    : [];

  const handleModify = () => {
    onSubmit("modify", {
      workers: selectedWorkers,
      aggregator_prompt: aggregatorPrompt,
    });
  };

  const footer = (
    <div
      style={{
        display: "flex",
        alignItems: "center",
        justifyContent: "space-between",
        gap: 8,
      }}
    >
      <Space>
        <Button
          danger
          disabled={loading}
          onClick={() => onSubmit("reject")}
        >
          否决
        </Button>
        <Button disabled={loading} onClick={onCancel}>
          取消
        </Button>
      </Space>
      {isPlan ? (
        <Space>
          <Button
            type="primary"
            disabled={loading}
            onClick={() => onSubmit("approve")}
          >
            批准并继续
          </Button>
          <Button disabled={loading} onClick={handleModify}>
            修改后继续
          </Button>
        </Space>
      ) : (
        <Button
          type="primary"
          disabled={loading}
          onClick={() => onSubmit("approve_aggregate")}
        >
          确认聚合
        </Button>
      )}
    </div>
  );

  return (
    <Modal
      open={open}
      width={720}
      title={isPlan ? "计划审批" : "结果审批"}
      onCancel={onCancel}
      footer={footer}
      maskClosable={!loading}
      destroyOnHidden
    >
      {isPlan ? (
        <Space direction="vertical" style={{ width: "100%" }} size="middle">
          {payload.manager_reasoning && (
            <div>
              <Typography.Text strong>Manager 决策理由</Typography.Text>
              <Typography.Paragraph
                style={{ marginTop: 4, whiteSpace: "pre-wrap" }}
              >
                {payload.manager_reasoning}
              </Typography.Paragraph>
            </div>
          )}

          <div>
            <Typography.Text strong>计划执行的成员</Typography.Text>
            {workers && workerOptions.length > 0 ? (
              <Checkbox.Group
                style={{ marginTop: 8, display: "block" }}
                options={workerOptions}
                value={selectedWorkers}
                disabled={loading}
                onChange={(values) => setSelectedWorkers(values as number[])}
              />
            ) : (
              <div style={{ marginTop: 4, color: "#666", fontSize: 13 }}>
                {proposed.length ? (
                  proposed.map((id) => (
                    <Tag key={id} style={{ marginBottom: 4 }}>
                      成员 {id}
                    </Tag>
                  ))
                ) : (
                  <span style={{ color: "#999" }}>（无）</span>
                )}
              </div>
            )}
          </div>

          <div>
            <Typography.Text strong>聚合 prompt</Typography.Text>
            <Input.TextArea
              style={{ marginTop: 4 }}
              rows={4}
              value={aggregatorPrompt}
              disabled={loading}
              onChange={(e) => setAggregatorPrompt(e.target.value)}
              placeholder="聚合 prompt(留空则用默认)"
            />
          </div>
        </Space>
      ) : (
        <Space direction="vertical" style={{ width: "100%" }} size="middle">
          <div>
            <Typography.Text strong>成员产出</Typography.Text>
            <Collapse
              style={{ marginTop: 8 }}
              items={workerOutputs.map((output, idx) => ({
                key: String(output.member_id ?? idx),
                label:
                  output.agent_name?.trim() ||
                  `成员 ${output.member_id ?? "?"}`,
                children: (
                  <pre
                    style={{
                      whiteSpace: "pre-wrap",
                      wordBreak: "break-word",
                      background: "#fafafa",
                      padding: 8,
                      borderRadius: 4,
                      fontSize: 12,
                      margin: 0,
                      maxHeight: 320,
                      overflow: "auto",
                    }}
                  >
                    {output.response ?? ""}
                  </pre>
                ),
              }))}
            />
          </div>

          {payload.proposed_final_answer && (
            <Collapse
              items={[
                {
                  key: "final-answer",
                  label: "建议的最终答案",
                  children: (
                    <Typography.Paragraph
                      style={{ whiteSpace: "pre-wrap", marginBottom: 0 }}
                    >
                      {payload.proposed_final_answer}
                    </Typography.Paragraph>
                  ),
                },
              ]}
            />
          )}
        </Space>
      )}
    </Modal>
  );
}
