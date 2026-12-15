// frontend/components/agent-team/TeamChatModal.tsx
// 团队对话弹窗 —— 跑在 P2-5 的 `/agent-teams/{tid}/runs` 主路径上。
//
// 2026-12-15:从 `app/dashboard/agent/team/page.tsx` 里抽出来,并把发送链路
// 从已 sunset 的 `POST /agent-teams/{id}/chat`(2027-01-31,见
// `backend/lumen_api/deprecation.py`)迁到 `/runs`:
//
//   1. POST /runs 建 run 记录(不执行图)
//   2. GET /runs/{rid}/stream 订阅执行流 → 节点事件实时渲染成时间线
//   3. 收到 interrupt → RunApprovalModal 审批 → POST /resume → 重新订阅
//   4. run_done → 从服务端重拉一次消息(带 worker_outputs 元数据)
//
// **为什么 run_done 之后要回服务端重拉**:后端图的 `persist` 节点把
// `routing_decision` / `worker_outputs` / `policy_used` / `manager_reasoning`
// 写进 assistant 消息的 `msg_metadata`,而 SSE 的 `run_done` 只带
// `final_answer` —— 想让消息下方那张折叠区(策略 / Manager 思路 / Worker
// 输出)显示出来,必须回服务端拿一次。
//
// 约定:
//   - 不弹 antd toast —— 本项目没有 `<App>` provider,静态 message 在
//     Next.js 15 的并发渲染下经常不显示(见 memory 里的 antd 坑)。错误一律
//     用内联 Alert 呈现。

"use client";

import { useCallback, useEffect, useRef, useState } from "react";
import {
  Alert,
  Avatar,
  Button,
  Card,
  Empty,
  Input,
  List,
  Modal,
  Popconfirm,
  Space,
  Spin,
  Switch,
  Tag,
  Tooltip,
} from "antd";
import {
  DeleteOutlined,
  MessageOutlined,
  PlusOutlined,
  RobotOutlined,
  SendOutlined,
  UserOutlined,
} from "@ant-design/icons";

import {
  agentTeamApi,
  RoutePolicy,
  TeamChatResponse,
  TeamConversation,
  TeamMessage,
  TeamMessageMetadata,
  WorkerOutput,
} from "@/services/agentTeam";
import { createRun, resumeRun, streamRun } from "@/services/agentTeamRun";
import type { InterruptPayload, ResumeAction } from "@/types/agent_team_run";
import type { Agent } from "@/types/api";
import { AgentKBBanner } from "@/components/agent/AgentKBBanner";
import { RunApprovalModal, type RunApprovalWorker } from "./RunApprovalModal";
import { RunTimeline, type RunTimelineEntry } from "./RunTimeline";

/** 弹窗里的一条消息。`team` 存在 = 助手消息(带折叠区的元数据)。 */
type ChatMessage = {
  role: "user" | "assistant";
  content: string;
  team?: TeamChatResponse;
};

/** 团队摘要 —— 弹窗只需要 id / name / manager。 */
export interface TeamChatTarget {
  id: number;
  name?: string | null;
  /** manager agent id —— 用来在顶部显示「已加载知识库」横幅。 */
  manager_agent_id?: number | null;
}

export interface TeamChatModalProps {
  open: boolean;
  /** 要对话的团队;null 表示还没选。 */
  team: TeamChatTarget | null;
  /** manager agent —— 只用来显示「已加载知识库」横幅。 */
  managerAgent?: Agent;
  onClose: () => void;
}

/**
 * 把服务端 messages 转成弹窗里的消息形状。
 *
 * assistant 消息的 `metadata` JSON 拆开塞进 `team` 字段,让折叠区
 * (worker_outputs / manager_reasoning / routing_decision / policy_used)
 * 不必再发一次请求就能渲染。
 */
function convertDbMessagesToChat(msgs: TeamMessage[]): ChatMessage[] {
  return msgs
    .filter((m) => m.role === "user" || m.role === "assistant")
    .map((m) => {
      if (m.role === "assistant") {
        const meta = (m.metadata || {}) as TeamMessageMetadata;
        return {
          role: "assistant" as const,
          content: m.content,
          team: {
            final_answer: m.content,
            manager_reasoning: meta.manager_reasoning ?? null,
            routing_decision: meta.routing_decision ?? null,
            worker_outputs: (meta.worker_outputs as WorkerOutput[]) || [],
            policy_used: (meta.policy_used as RoutePolicy) || "manager_decides",
            team_id: 0,
            conversation_id: m.conversation_id,
          },
        };
      }
      return { role: "user" as const, content: m.content };
    });
}

export default function TeamChatModal({
  open,
  team,
  managerAgent,
  onClose,
}: TeamChatModalProps) {
  // ---- 对话历史 ----
  const [teamConvs, setTeamConvs] = useState<TeamConversation[]>([]);
  const [currentConvId, setCurrentConvId] = useState<number | null>(null);
  const [chatMessages, setChatMessages] = useState<ChatMessage[]>([]);
  const [loadingMessages, setLoadingMessages] = useState(false);

  // ---- 输入 ----
  const [chatInput, setChatInput] = useState("");
  const [chatSending, setChatSending] = useState(false);

  // ---- 执行流 ----
  const [timeline, setTimeline] = useState<RunTimelineEntry[]>([]);
  const [streaming, setStreaming] = useState(false);
  const [activeRunId, setActiveRunId] = useState<number | null>(null);
  const [error, setError] = useState<string | null>(null);

  // ---- HiTL ----
  const [interrupt, setInterrupt] = useState<InterruptPayload | null>(null);
  const [approving, setApproving] = useState(false);
  const [hilEnabled, setHilEnabled] = useState(false);
  const [workers, setWorkers] = useState<RunApprovalWorker[]>([]);

  // 订阅流的 AbortController —— 换 run / 关弹窗时把上一个流掐掉。
  const abortRef = useRef<AbortController | null>(null);
  // 节点序号 —— 同一个图节点名会出现多次(run_worker 扇出多个成员),
  // 光靠 step 名字没法把 node_start / node_end 配对。
  const seqRef = useRef(0);

  useEffect(() => {
    return () => {
      abortRef.current?.abort();
    };
  }, []);

  // ---- 打开弹窗:重置状态 + 拉对话列表 ----
  useEffect(() => {
    if (!open || !team) return;
    setChatMessages([]);
    setChatInput("");
    setCurrentConvId(null);
    setTimeline([]);
    setInterrupt(null);
    setError(null);
    setActiveRunId(null);
    seqRef.current = 0;

    let cancelled = false;
    (async () => {
      try {
        const res = await agentTeamApi.listConversations(team.id);
        if (cancelled) return;
        if (res.data.code === 200) {
          const list = res.data.data || [];
          setTeamConvs(list);
          if (list.length > 0) setCurrentConvId(list[0].id);
        } else {
          setTeamConvs([]);
        }
      } catch {
        // 拉不到历史不致命 —— 用户照样能发第一条消息,后端会按需建对话。
        if (!cancelled) setTeamConvs([]);
      }
    })();
    return () => {
      cancelled = true;
    };
  }, [open, team]);

  // ---- 拉团队成员(HiTL 审批控件要按 member_id 显示成员名)----
  useEffect(() => {
    if (!open || !team) return;
    let cancelled = false;
    agentTeamApi
      .get(team.id)
      .then((res) => {
        if (cancelled) return;
        const detail = res.data.data;
        setWorkers(
          (detail?.members || []).map((m: any) => ({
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
  }, [open, team]);

  // ---- 拉某个对话的历史消息 ----
  const loadMessages = useCallback(
    async (convId: number) => {
      if (!team) return;
      try {
        const res = await agentTeamApi.getMessages(team.id, convId);
        if (res.data.code === 200) {
          setChatMessages(convertDbMessagesToChat(res.data.data || []));
        }
      } catch {
        setError("加载历史消息失败");
      }
    },
    [team],
  );

  // 切换对话时重拉消息。effect 驱动而不是内联 await —— 连续点不同对话时
  // React 的 state 更新才不会出现竞态。
  useEffect(() => {
    if (!team || currentConvId === null) return;
    let cancelled = false;
    setLoadingMessages(true);
    loadMessages(currentConvId).finally(() => {
      if (!cancelled) setLoadingMessages(false);
    });
    return () => {
      cancelled = true;
    };
  }, [team, currentConvId, loadMessages]);

  // ---- 刷新侧边栏对话列表 ----
  const refreshConversations = useCallback(async () => {
    if (!team) return;
    try {
      const res = await agentTeamApi.listConversations(team.id);
      if (res.data.code === 200) setTeamConvs(res.data.data || []);
    } catch {
      // 侧边栏刷新失败不影响主流程
    }
  }, [team]);

  // ---- 订阅执行流 ----
  const subscribe = useCallback(
    async (runId: number) => {
      // 上一个流先掐掉 —— 同一个 run 同时只允许一个执行流。
      abortRef.current?.abort();
      const controller = new AbortController();
      abortRef.current = controller;

      setStreaming(true);
      setError(null);
      try {
        for await (const ev of streamRun(team!.id, runId, {
          signal: controller.signal,
        })) {
          switch (ev.event) {
            case "run_started":
              setActiveRunId(ev.data.run_id);
              break;
            case "node_start": {
              const step = ev.data.step;
              seqRef.current += 1;
              setTimeline((prev) => [
                ...prev,
                {
                  key: `${step}-${seqRef.current}`,
                  step,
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
                // 会有多个同名节点,后端没透出 task id,只能就近配。
                for (let i = prev.length - 1; i >= 0; i -= 1) {
                  if (prev[i].step === data.step && prev[i].status === "running") {
                    const next = [...prev];
                    next[i] = {
                      ...next[i],
                      status: "done" as const,
                      summary: data,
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
                    summary: data,
                    endedAt: Date.now(),
                  },
                ];
              });
              break;
            }
            case "interrupt":
              // HiTL 中断 —— 流会正常关闭,等用户决策后再重新订阅。
              setInterrupt(ev.data.payload);
              setStreaming(false);
              break;
            case "run_done": {
              setActiveRunId(ev.data.run_id);
              setStreaming(false);
              if (ev.data.conversation_id) {
                setCurrentConvId(ev.data.conversation_id);
              }
              // 重拉一次消息 —— worker_outputs 等元数据在服务端。
              await loadMessages(ev.data.conversation_id);
              await refreshConversations();
              break;
            }
            case "error":
              setError(ev.data.error);
              setStreaming(false);
              break;
          }
        }
      } catch (err) {
        // 主动 abort 不算错误。
        if (!controller.signal.aborted) {
          setError(err instanceof Error ? err.message : String(err));
        }
      } finally {
        if (!controller.signal.aborted) setStreaming(false);
      }
    },
    [loadMessages, refreshConversations],
  );

  // ---- 发一条消息 ----
  const sendTeamMessage = async () => {
    const text = chatInput.trim();
    if (!text || !team) return;
    setChatInput("");
    setChatSending(true);
    setError(null);
    setTimeline([]);
    setInterrupt(null);
    seqRef.current = 0;
    // 乐观上屏 —— 服务端落库在图的 load_context 节点,失败时下面会重拉。
    setChatMessages((prev) => [...prev, { role: "user", content: text }]);
    try {
      const run = await createRun(team.id, {
        message: text,
        conversation_id: currentConvId ?? undefined,
        enable_hil: hilEnabled,
      });
      setActiveRunId(run.id);
      await subscribe(run.id);
    } catch (err) {
      setError(err instanceof Error ? err.message : String(err));
    } finally {
      setChatSending(false);
    }
  };

  // ---- HiTL 决策 ----
  const handleApprove = async (
    action: ResumeAction,
    payload?: Record<string, any>,
  ) => {
    if (!activeRunId || !team) return;
    setApproving(true);
    setError(null);
    try {
      await resumeRun(team.id, activeRunId, action, payload);
      setInterrupt(null);
      if (action === "reject") {
        // 否决 = run 直接取消,不再续跑。
        setStreaming(false);
        await refreshConversations();
        return;
      }
      // 决策只是落库,图还没继续跑 —— 要重新订阅流。
      await subscribe(activeRunId);
    } catch (err) {
      setError(err instanceof Error ? err.message : String(err));
    } finally {
      setApproving(false);
    }
  };

  // ---- 新建对话 ----
  const handleNewConversation = async () => {
    if (!team) return;
    try {
      const res = await agentTeamApi.createConversation(team.id);
      if (res.data.code === 200) {
        const conv = res.data.data as TeamConversation;
        setTeamConvs((prev) => [conv, ...prev]);
        setCurrentConvId(conv.id);
        setChatMessages([]);
      }
    } catch {
      setError("新建对话失败");
    }
  };

  // ---- 删除对话 ----
  const handleDeleteConversation = async (convId: number) => {
    if (!team) return;
    try {
      const res = await agentTeamApi.deleteConversation(team.id, convId);
      if (res.data.code !== 200) {
        setError("删除失败");
        return;
      }
      const remaining = teamConvs.filter((c) => c.id !== convId);
      setTeamConvs(remaining);
      if (currentConvId === convId) {
        setCurrentConvId(remaining[0]?.id ?? null);
        setChatMessages([]);
      }
    } catch {
      setError("删除失败");
    }
  };

  const busy = chatSending || streaming;

  return (
    <Modal
      title={`与团队 ${team?.name || ""} 对话`}
      open={open}
      onCancel={onClose}
      footer={null}
      width={1000}
      styles={{ body: { padding: 0 } }}
      destroyOnHidden
    >
      <div style={{ display: "flex", height: 560 }}>
        {/* 侧边栏 —— 团队对话列表 */}
        <div
          style={{
            width: 260,
            minWidth: 260,
            borderRight: "1px solid #f0f0f0",
            display: "flex",
            flexDirection: "column",
            background: "#fafafa",
          }}
        >
          <div style={{ padding: 12 }}>
            <Button
              type="primary"
              icon={<PlusOutlined />}
              block
              onClick={handleNewConversation}
            >
              新建对话
            </Button>
          </div>
          <div style={{ flex: 1, overflowY: "auto" }}>
            {teamConvs.length === 0 ? (
              <div
                style={{
                  textAlign: "center",
                  color: "#999",
                  padding: "24px 12px",
                  fontSize: 12,
                }}
              >
                尚无历史对话
              </div>
            ) : (
              <List
                dataSource={teamConvs}
                renderItem={(item) => (
                  <List.Item
                    key={item.id}
                    onClick={() => setCurrentConvId(item.id)}
                    actions={[
                      <Popconfirm
                        key="delete"
                        title="删除该对话?"
                        okText="删除"
                        cancelText="取消"
                        okButtonProps={{ danger: true }}
                        onConfirm={(e) => {
                          e?.stopPropagation();
                          handleDeleteConversation(item.id);
                        }}
                        onCancel={(e) => e?.stopPropagation()}
                      >
                        <Button
                          type="text"
                          size="small"
                          danger
                          icon={<DeleteOutlined />}
                          aria-label="删除"
                          onClick={(e) => e.stopPropagation()}
                        />
                      </Popconfirm>,
                    ]}
                    style={{
                      cursor: "pointer",
                      background:
                        currentConvId === item.id ? "#e6f7ff" : "transparent",
                      padding: "10px 12px",
                      borderBottom: "1px solid #f0f0f0",
                    }}
                  >
                    <List.Item.Meta
                      avatar={
                        <MessageOutlined
                          style={{
                            color:
                              currentConvId === item.id ? "#1890ff" : "#999",
                          }}
                        />
                      }
                      title={
                        <Tooltip
                          title={item.title || "新对话"}
                          placement="topLeft"
                        >
                          <span
                            style={{
                              display: "inline-block",
                              maxWidth: 170,
                              overflow: "hidden",
                              textOverflow: "ellipsis",
                              whiteSpace: "nowrap",
                            }}
                          >
                            {item.title || "新对话"}
                          </span>
                        </Tooltip>
                      }
                    />
                  </List.Item>
                )}
              />
            )}
          </div>
        </div>

        {/* 消息区 */}
        <div
          style={{
            flex: 1,
            display: "flex",
            flexDirection: "column",
            minWidth: 0,
          }}
        >
          {managerAgent ? <AgentKBBanner agent={managerAgent} /> : null}

          {error && (
            <Alert
              type="error"
              showIcon
              message="团队对话出错"
              description={error}
              closable
              onClose={() => setError(null)}
            />
          )}

          <Card
            size="small"
            style={{ flex: 1, overflowY: "auto", margin: 0 }}
            styles={{ body: { padding: 12 } }}
          >
            {loadingMessages ? (
              <div style={{ textAlign: "center", padding: 48 }}>
                <Spin tip="加载历史消息..." />
              </div>
            ) : chatMessages.length === 0 ? (
              <Empty description="开始一轮团队协作吧" />
            ) : (
              <List
                dataSource={chatMessages}
                renderItem={(msg, idx) => (
                  <List.Item
                    key={idx}
                    style={{
                      display: "flex",
                      flexDirection: "column",
                      alignItems:
                        msg.role === "user" ? "flex-end" : "flex-start",
                    }}
                  >
                    <Space align="start">
                      {msg.role === "assistant" && (
                        <Avatar
                          icon={<RobotOutlined />}
                          style={{ backgroundColor: "#722ed1" }}
                        />
                      )}
                      <Card
                        size="small"
                        style={{
                          maxWidth: "85%",
                          backgroundColor:
                            msg.role === "user" ? "#1890ff" : "#f5f5f5",
                          color: msg.role === "user" ? "#fff" : "#000",
                        }}
                      >
                        {msg.content}
                      </Card>
                      {msg.role === "user" && (
                        <Avatar
                          icon={<UserOutlined />}
                          style={{ backgroundColor: "#52c41a" }}
                        />
                      )}
                    </Space>
                    {msg.team && (
                      <div
                        style={{
                          marginTop: 6,
                          marginLeft: msg.role === "user" ? 0 : 44,
                          fontSize: 12,
                          color: "#888",
                          width: "100%",
                        }}
                      >
                        <div>
                          <b>策略：</b>
                          <Tag color="blue">{msg.team.policy_used}</Tag>
                          {msg.team.routing_decision?.length ? (
                            <Tag color="geekblue">
                              路由: {msg.team.routing_decision.join(", ")}
                            </Tag>
                          ) : null}
                        </div>
                        {msg.team.manager_reasoning && (
                          <div style={{ marginTop: 2 }}>
                            <b>Manager 思路：</b>
                            {msg.team.manager_reasoning}
                          </div>
                        )}
                        {msg.team.worker_outputs?.length > 0 && (
                          <div style={{ marginTop: 6 }}>
                            <b>Worker 输出：</b>
                            {msg.team.worker_outputs.map(
                              (wo: WorkerOutput, i) => (
                                <Card
                                  key={i}
                                  size="small"
                                  style={{ marginTop: 4, background: "#fafafa" }}
                                >
                                  <div style={{ fontSize: 12, color: "#555" }}>
                                    <Tag color="purple">
                                      {wo.role || "worker"}
                                    </Tag>
                                    {wo.agent_name || `agent#${wo.agent_id}`}
                                  </div>
                                  <div style={{ whiteSpace: "pre-wrap" }}>
                                    {wo.response}
                                  </div>
                                </Card>
                              ),
                            )}
                          </div>
                        )}
                      </div>
                    )}
                  </List.Item>
                )}
              />
            )}
          </Card>

          {/* 执行过程时间线 —— 只在有节点事件时出现 */}
          {timeline.length > 0 && (
            <div style={{ padding: "0 12px 8px" }}>
              <RunTimeline entries={timeline} loading={streaming} />
            </div>
          )}

          <Space.Compact style={{ width: "100%", padding: "0 12px 12px 0" }}>
            <Input
              value={chatInput}
              onChange={(e) => setChatInput(e.target.value)}
              onPressEnter={sendTeamMessage}
              placeholder="向团队提问..."
              disabled={busy}
            />
            <Button
              type="primary"
              icon={<SendOutlined />}
              onClick={sendTeamMessage}
              loading={busy}
            >
              发送
            </Button>
          </Space.Compact>
          <div style={{ padding: "0 12px 10px" }}>
            <Switch
              size="small"
              checked={hilEnabled}
              onChange={setHilEnabled}
              checkedChildren="人在环中"
              unCheckedChildren="一路跑到底"
            />
            <span style={{ marginLeft: 8, fontSize: 12, color: "#888" }}>
              人在环中:跑成员前先审计划,聚合前再确认一次
            </span>
          </div>
        </div>
      </div>

      <RunApprovalModal
        open={!!interrupt}
        payload={interrupt}
        workers={workers}
        loading={approving}
        onCancel={() => setInterrupt(null)}
        onSubmit={handleApprove}
      />
    </Modal>
  );
}
