// frontend/components/agent-team/TeamRunsPanel.tsx
// P2-5 — 团队 run 的操作面板:建 run / 订阅执行流 / HiTL 审批 / 时间旅行。
//
// 这是后端 /agent-teams/{tid}/runs 那条线的完整前端入口。旧的
// /agent-teams/{id}/chat 是一次性 POST(不流式、不能审批、没有 checkpoint),
// 已在 sunset 日历上(2027-01-31,见 backend/lumen_api/deprecation.py)。
//
// 交互主线:
//   1. 输入消息 → POST /runs 建 run 记录(不执行图)
//   2. 订阅 GET /runs/{rid}/stream,按事件推进时间线
//   3. 收到 interrupt → 弹审批控件 → POST /resume 提交决策
//   4. 重新订阅流续跑(一个 SSE 连接只干一件事)
//   5. run_done → 刷新列表 + 拉 checkpoint 列表(时间旅行面板的数据源)
//
// 错误一律用内联 Alert 呈现,不用 toast —— 本项目没有 antd 的 <App> provider,
// 静态 message 在 Next.js 15 的并发渲染下经常不显示(见 memory 里的 antd 坑)。

"use client";

import { useCallback, useEffect, useMemo, useRef, useState } from "react";
import {
  Alert,
  Button,
  Card,
  Col,
  Empty,
  Input,
  Row,
  Space,
  Spin,
  Switch,
  Table,
  Tag,
  Typography,
} from "antd";
import type { ColumnsType } from "antd/es/table";
import { PlayCircleOutlined, ReloadOutlined } from "@ant-design/icons";

import { agentTeamApi } from "@/services/agentTeam";
import {
  createRun,
  getCheckpoint,
  listCheckpoints,
  listRuns,
  resumeRun,
  streamRun,
} from "@/services/agentTeamRun";
import type {
  AgentRun,
  AgentRunListParams,
  AgentRunStatus,
  CheckpointSummary,
  InterruptPayload,
  ResumeAction,
} from "@/types/agent_team_run";
import { RunTimeline, type RunTimelineEntry } from "./RunTimeline";
import { RunApprovalModal, type RunApprovalWorker } from "./RunApprovalModal";
import { CheckpointPanel } from "./CheckpointPanel";

const { TextArea } = Input;
const { Paragraph, Text } = Typography;

/** 状态 → antd Tag 颜色。 */
const STATUS_COLOR: Record<AgentRunStatus, string> = {
  running: "processing",
  awaiting_plan: "warning",
  awaiting_result: "warning",
  completed: "success",
  failed: "error",
  cancelled: "default",
};

const STATUS_LABEL: Record<AgentRunStatus, string> = {
  running: "执行中",
  awaiting_plan: "等待计划审批",
  awaiting_result: "等待结果确认",
  completed: "已完成",
  failed: "失败",
  cancelled: "已取消",
};

export interface TeamRunsPanelProps {
  teamId: number;
  /** 团队名 —— 只用于标题展示。 */
  teamName?: string;
}

export default function TeamRunsPanel({ teamId, teamName }: TeamRunsPanelProps) {
  // ---- run 列表 ----
  const [runs, setRuns] = useState<AgentRun[]>([]);
  const [listLoading, setListLoading] = useState(false);
  const [listError, setListError] = useState<string | null>(null);
  const [page, setPage] = useState(1);
  const [pageSize, setPageSize] = useState(10);
  const [total, setTotal] = useState(0);
  const [statusFilter, setStatusFilter] = useState<AgentRunStatus | undefined>(
    undefined,
  );

  // ---- 当前 run / 执行流 ----
  const [selectedRun, setSelectedRun] = useState<AgentRun | null>(null);
  const [timeline, setTimeline] = useState<RunTimelineEntry[]>([]);
  const [streaming, setStreaming] = useState(false);
  const [streamError, setStreamError] = useState<string | null>(null);
  const [finalAnswer, setFinalAnswer] = useState<string | null>(null);

  // ---- HiTL ----
  const [interrupt, setInterrupt] = useState<InterruptPayload | null>(null);
  const [approving, setApproving] = useState(false);

  // ---- 新建 run ----
  const [message, setMessage] = useState("");
  const [enableHil, setEnableHil] = useState(true);
  const [creating, setCreating] = useState(false);

  // ---- checkpoint(时间旅行)----
  const [checkpoints, setCheckpoints] = useState<CheckpointSummary[]>([]);
  const [checkpointLoading, setCheckpointLoading] = useState(false);
  const [selectedCheckpointId, setSelectedCheckpointId] = useState<string | null>(
    null,
  );
  const [snapshot, setSnapshot] = useState<Record<string, any> | null>(null);
  const [snapshotLoading, setSnapshotLoading] = useState(false);

  // 团队成员 —— 审批控件要按 member_id 显示成员名
  const [workers, setWorkers] = useState<RunApprovalWorker[]>([]);

  // 订阅流的 AbortController:切 run / 卸载时把上一个流掐掉
  const abortRef = useRef<AbortController | null>(null);
  // 节点序号 —— 同一个图节点名会出现多次(run_worker 扇出多个成员),
  // 光靠 step 名字没法把 node_start / node_end 配对
  const seqRef = useRef(0);

  useEffect(() => {
    return () => {
      abortRef.current?.abort();
    };
  }, []);

  // ---- 拉团队成员(审批控件要用)----
  useEffect(() => {
    let cancelled = false;
    agentTeamApi
      .get(teamId)
      .then((res) => {
        if (cancelled) return;
        const team = res.data.data;
        setWorkers(
          (team?.members || []).map((m) => ({
            id: m.id,
            name: m.agent_name || `Agent #${m.agent_id}`,
            role: m.role,
          })),
        );
      })
      .catch(() => {
        // 成员名拿不到不影响主流程 —— 审批控件会退化成只显示 member_id
      });
    return () => {
      cancelled = true;
    };
  }, [teamId]);

  // ---- 拉 run 列表 ----
  const refreshRuns = useCallback(async () => {
    setListLoading(true);
    setListError(null);
    try {
      const params: AgentRunListParams = {
        page,
        page_size: pageSize,
        status: statusFilter,
      };
      const result = await listRuns(teamId, params);
      setRuns(result.items);
      setTotal(result.total);
    } catch (err) {
      setListError(err instanceof Error ? err.message : String(err));
    } finally {
      setListLoading(false);
    }
  }, [teamId, page, pageSize, statusFilter]);

  useEffect(() => {
    refreshRuns();
  }, [refreshRuns]);

  // ---- 拉 checkpoint 列表 ----
  const refreshCheckpoints = useCallback(
    async (runId: number) => {
      setCheckpointLoading(true);
      setSelectedCheckpointId(null);
      setSnapshot(null);
      try {
        setCheckpoints(await listCheckpoints(teamId, runId));
      } catch {
        // checkpoint 不可用(后端 checkpointer 关了 / PG 挂了)不影响主流程
        setCheckpoints([]);
      } finally {
        setCheckpointLoading(false);
      }
    },
    [teamId],
  );

  // ---- 订阅执行流 ----
  const subscribe = useCallback(
    async (runId: number) => {
      // 上一个流先掐掉 —— 同一个 run 同时只允许一个执行流
      abortRef.current?.abort();
      const controller = new AbortController();
      abortRef.current = controller;

      setStreaming(true);
      setStreamError(null);
      try {
        for await (const ev of streamRun(teamId, runId, {
          signal: controller.signal,
        })) {
          switch (ev.event) {
            case "run_started":
              break;
            case "node_start": {
              // AgentRunStreamEvent 是可辨识联合 —— switch 之后 data 已自动收窄
              const data = ev.data;
              seqRef.current += 1;
              setTimeline((prev) => [
                ...prev,
                {
                  key: `${data.step}-${seqRef.current}`,
                  step: data.step,
                  status: "running" as const,
                  startedAt: Date.now(),
                },
              ]);
              break;
            }
            case "node_end": {
              const data = ev.data;
              setTimeline((prev) => {
                // 配对最近一个还在 running 的同名节点 —— run_worker 扇出时
                // 会有多个同名节点,后端没透出 task id,只能就近配
                for (let i = prev.length - 1; i >= 0; i -= 1) {
                  if (prev[i].step === data.step && prev[i].status === "running") {
                    const next = [...prev];
                    next[i] = {
                      ...next[i],
                      status: "done" as const,
                      summary: data as never,
                      endedAt: Date.now(),
                    };
                    return next;
                  }
                }
                seqRef.current += 1;
                return [
                  ...prev,
                  {
                    key: `${data.step}-${seqRef.current}`,
                    step: data.step,
                    status: "done" as const,
                    summary: data as never,
                    endedAt: Date.now(),
                  },
                ];
              });
              break;
            }
            case "interrupt": {
              setInterrupt(ev.data.payload);
              break;
            }
            case "run_done": {
              const data = ev.data;
              setFinalAnswer(data.final_answer ?? null);
              setStreaming(false);
              refreshRuns();
              refreshCheckpoints(runId);
              break;
            }
            case "error": {
              setStreamError(ev.data.error);
              setStreaming(false);
              refreshRuns();
              break;
            }
          }
        }
      } catch (err) {
        // 主动 abort 不算错误
        if (!controller.signal.aborted) {
          setStreamError(err instanceof Error ? err.message : String(err));
        }
      } finally {
        if (!controller.signal.aborted) setStreaming(false);
      }
    },
    [teamId, refreshRuns, refreshCheckpoints],
  );

  // ---- 新建 run ----
  const handleCreate = async () => {
    const trimmed = message.trim();
    if (!trimmed) return;
    setCreating(true);
    setStreamError(null);
    setFinalAnswer(null);
    setTimeline([]);
    seqRef.current = 0;
    try {
      const run = await createRun(teamId, {
        message: trimmed,
        enable_hil: enableHil,
      });
      setSelectedRun(run);
      setMessage("");
      await subscribe(run.id);
    } catch (err) {
      setStreamError(err instanceof Error ? err.message : String(err));
    } finally {
      setCreating(false);
    }
  };

  // ---- 选中一个已有 run ----
  const handleSelectRun = async (run: AgentRun) => {
    abortRef.current?.abort();
    setSelectedRun(run);
    setTimeline([]);
    seqRef.current = 0;
    setStreamError(null);
    setFinalAnswer(run.final_answer ?? null);
    setInterrupt(run.interrupt_payload ?? null);
    await refreshCheckpoints(run.id);
    // 还在跑的 run 自动接上流,让用户能继续看执行过程
    if (run.status === "running") {
      subscribe(run.id);
    }
  };

  // ---- HiTL 决策 ----
  const handleApprove = async (
    action: ResumeAction,
    payload?: Record<string, any>,
  ) => {
    if (!selectedRun) return;
    setApproving(true);
    setStreamError(null);
    try {
      const updated = await resumeRun(teamId, selectedRun.id, action, payload);
      setSelectedRun(updated);
      setInterrupt(null);
      if (action === "reject") {
        // 否决 = run 直接取消,不再续跑
        refreshRuns();
        return;
      }
      // 决策只是落库,图还没继续跑 —— 要重新订阅流
      subscribe(updated.id);
    } catch (err) {
      setStreamError(err instanceof Error ? err.message : String(err));
    } finally {
      setApproving(false);
    }
  };

  // ---- 时间旅行:看某个 checkpoint 的快照 ----
  const handleSelectCheckpoint = async (checkpointId: string) => {
    if (!selectedRun) return;
    setSelectedCheckpointId(checkpointId);
    setSnapshotLoading(true);
    setSnapshot(null);
    try {
      setSnapshot(await getCheckpoint(teamId, selectedRun.id, checkpointId));
    } catch (err) {
      setSnapshot(null);
      setStreamError(err instanceof Error ? err.message : String(err));
    } finally {
      setSnapshotLoading(false);
    }
  };

  const columns: ColumnsType<AgentRun> = useMemo(
    () => [
      {
        title: "ID",
        dataIndex: "id",
        key: "id",
        width: 70,
      },
      {
        title: "状态",
        dataIndex: "status",
        key: "status",
        width: 130,
        render: (status: AgentRunStatus) => (
          <Tag color={STATUS_COLOR[status] || "default"}>
            {STATUS_LABEL[status] || status}
          </Tag>
        ),
      },
      {
        title: "创建时间",
        dataIndex: "created_at",
        key: "created_at",
        width: 170,
        render: (v?: string | null) =>
          v ? new Date(v).toLocaleString() : "—",
      },
      {
        title: "耗时",
        dataIndex: "latency_ms",
        key: "latency_ms",
        width: 90,
        render: (v?: number | null) =>
          v ? `${Math.round(v / 100) / 10}s` : "—",
      },
    ],
    [],
  );

  return (
    <Space direction="vertical" size={16} style={{ width: "100%" }}>
      {/* 建 run */}
      <Card size="small" title="发起一次团队运行">
        <Space direction="vertical" style={{ width: "100%" }}>
          <TextArea
            rows={3}
            value={message}
            onChange={(e) => setMessage(e.target.value)}
            placeholder="描述这次要交给团队的任务…"
            onPressEnter={(e) => {
              // 组合键之外的 Enter 直接发;Shift+Enter 换行
              if (!e.shiftKey) {
                e.preventDefault();
                handleCreate();
              }
            }}
          />
          <Space>
            <Switch
              checked={enableHil}
              onChange={setEnableHil}
              checkedChildren="人在环中"
              unCheckedChildren="一路跑到底"
            />
            <Text type="secondary" style={{ fontSize: 12 }}>
              开启后:worker 跑之前先审计划,聚合之前再确认一次
            </Text>
            <Button
              type="primary"
              icon={<PlayCircleOutlined />}
              loading={creating}
              disabled={!message.trim()}
              onClick={handleCreate}
            >
              发起
            </Button>
            <Button
              icon={<ReloadOutlined />}
              onClick={refreshRuns}
              loading={listLoading}
            >
              刷新
            </Button>
          </Space>
        </Space>
      </Card>

      {listError && <Alert type="error" showIcon message="加载 run 列表失败" description={listError} />}
      {streamError && (
        <Alert type="error" showIcon message="执行流出错" description={streamError} />
      )}

      <Row gutter={16}>
        {/* run 列表 */}
        <Col xs={24} lg={10}>
          <Card size="small" title={`运行记录${teamName ? ` · ${teamName}` : ""}`}>
            <Table
              size="small"
              rowKey="id"
              columns={columns}
              dataSource={runs}
              loading={listLoading}
              pagination={{
                current: page,
                pageSize,
                total,
                showSizeChanger: true,
                showTotal: (t) => `共 ${t} 条`,
                onChange: (p, ps) => {
                  setPage(p);
                  setPageSize(ps);
                },
              }}
              onRow={(record) => ({
                onClick: () => handleSelectRun(record),
                style:
                  selectedRun?.id === record.id
                    ? { background: "#e6f4ff", cursor: "pointer" }
                    : { cursor: "pointer" },
              })}
              locale={{
                emptyText: (
                  <Empty
                    image={Empty.PRESENTED_IMAGE_SIMPLE}
                    description="还没有运行记录"
                  />
                ),
              }}
            />
          </Card>
        </Col>

        {/* 选中 run 的执行详情 */}
        <Col xs={24} lg={14}>
          <Card
            size="small"
            title={
              selectedRun ? (
                <Space>
                  <span>Run #{selectedRun.id}</span>
                  <Tag color={STATUS_COLOR[selectedRun.status] || "default"}>
                    {STATUS_LABEL[selectedRun.status] || selectedRun.status}
                  </Tag>
                  {streaming && <Spin size="small" />}
                </Space>
              ) : (
                "执行详情"
              )
            }
          >
            {!selectedRun ? (
              <Empty
                image={Empty.PRESENTED_IMAGE_SIMPLE}
                description="从左侧选一条运行记录,或在上方发起一次新的运行"
              />
            ) : (
              <Space direction="vertical" size={16} style={{ width: "100%" }}>
                {interrupt && (
                  <Alert
                    type="warning"
                    showIcon
                    message={
                      interrupt.phase === "plan"
                        ? "等待你审批执行计划"
                        : "等待你确认聚合结果"
                    }
                    description={
                      interrupt.manager_reasoning ||
                      "点下面的「审批」按钮处理这次中断。"
                    }
                    action={
                      <Button
                        type="primary"
                        size="small"
                        onClick={() => setInterrupt({ ...interrupt })}
                      >
                        审批
                      </Button>
                    }
                  />
                )}

                <div>
                  <Text strong>执行过程</Text>
                  <div style={{ marginTop: 8 }}>
                    <RunTimeline entries={timeline} loading={streaming} />
                  </div>
                </div>

                {finalAnswer && (
                  <div>
                    <Text strong>最终答案</Text>
                    <Paragraph
                      style={{
                        marginTop: 8,
                        padding: 12,
                        background: "#fafafa",
                        borderRadius: 6,
                        whiteSpace: "pre-wrap",
                      }}
                    >
                      {finalAnswer}
                    </Paragraph>
                  </div>
                )}

                <div>
                  <Text strong>时间旅行(checkpoint)</Text>
                  <div style={{ marginTop: 8 }}>
                    <CheckpointPanel
                      checkpoints={checkpoints}
                      loading={checkpointLoading}
                      selectedId={selectedCheckpointId}
                      onSelect={handleSelectCheckpoint}
                      snapshot={snapshot}
                      snapshotLoading={snapshotLoading}
                    />
                  </div>
                </div>
              </Space>
            )}
          </Card>
        </Col>
      </Row>

      <RunApprovalModal
        open={!!interrupt}
        payload={interrupt}
        workers={workers}
        loading={approving}
        onCancel={() => setInterrupt(null)}
        onSubmit={handleApprove}
      />
    </Space>
  );
}
