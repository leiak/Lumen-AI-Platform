"use client";

import { useEffect, useState } from "react";
import {
  Table,
  Button,
  Space,
  Modal,
  Form,
  Input,
  Select,
  message,
  Popconfirm,
  Card,
  Tag,
  Tabs,
  Avatar,
  List,
  Empty,
  Spin,
} from "antd";
import {
  PlusOutlined,
  TeamOutlined,
  DeleteOutlined,
  RobotOutlined,
} from "@ant-design/icons";
import type { ColumnsType } from "antd/es/table";
import { useRouter } from "next/navigation";
import {
  agentTeamApi,
  AgentTeam,
  AgentTeamSummary,
  RoutePolicy,
} from "@/services/agentTeam";
import { agentApi } from "@/services/agent";
import type { Agent } from "@/types/api";
import { AgentKBBanner } from "@/components/agent/AgentKBBanner";
import TeamChatModal, {
  type TeamChatTarget,
} from "@/components/agent-team/TeamChatModal";

const { TextArea } = Input;

const ROUTE_POLICY_OPTIONS: { value: RoutePolicy; label: string }[] = [
  { value: "manager_decides", label: "Manager decides" },
  { value: "round_robin", label: "Round robin" },
  { value: "first_match", label: "First match (keyword)" },
];

export default function AgentTeamPage() {
  const router = useRouter();
  const [teams, setTeams] = useState<AgentTeamSummary[]>([]);
  const [agents, setAgents] = useState<Agent[]>([]);
  const [loading, setLoading] = useState(false);
  // Server-side pagination state (see agent/page.tsx for the same
  // rationale — the Table was previously stuck on the first page).
  const [page, setPage] = useState(1);
  const [pageSize, setPageSize] = useState(10);
  const [total, setTotal] = useState(0);

  // Create modal
  const [createOpen, setCreateOpen] = useState(false);
  const [createForm] = Form.useForm();

  // Detail / edit modal
  const [detailOpen, setDetailOpen] = useState(false);
  const [detailTeam, setDetailTeam] = useState<AgentTeam | null>(null);
  const [detailLoading, setDetailLoading] = useState(false);

  // Add-member sub-modal
  const [addMemberOpen, setAddMemberOpen] = useState(false);
  const [addMemberForm] = Form.useForm();

  // Chat modal —— 具体实现搬到了 components/agent-team/TeamChatModal.tsx
  // (2026-12-15):发送链路从已 sunset 的 POST /agent-teams/{id}/chat 迁到了
  // P2-5 的 /runs 主路径(建 run → 订阅执行流 → HiTL 审批 → 重拉消息)。
  const [chatOpen, setChatOpen] = useState(false);
  const [chatTeam, setChatTeam] = useState<TeamChatTarget | null>(null);

  const fetchTeams = async () => {
    setLoading(true);
    try {
      const res = await agentTeamApi.list(page, pageSize);
      if (res.data.code === 200) {
        setTeams(res.data.data || []);
        setTotal(res.data.total || 0);
      }
    } catch (err) {
      message.error("获取团队列表失败");
    } finally {
      setLoading(false);
    }
  };

  const fetchAgents = async () => {
    try {
      const res = await agentApi.list(1, 100);
      if (res.data.code === 200) {
        setAgents(res.data.data || []);
      }
    } catch (err) {
      message.error("加载 Agent 列表失败");
    }
  };

  useEffect(() => {
    fetchTeams();
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [page, pageSize]);

  useEffect(() => {
    fetchAgents();
  }, []);

  const openDetail = async (id: number) => {
    setDetailOpen(true);
    setDetailLoading(true);
    try {
      const res = await agentTeamApi.get(id);
      if (res.data.code === 200) {
        setDetailTeam(res.data.data || null);
      } else {
        setDetailTeam(null);
      }
    } catch (err) {
      message.error("加载团队详情失败");
      setDetailOpen(false);
    } finally {
      setDetailLoading(false);
    }
  };

  const handleCreate = async (values: any) => {
    // P0-5 (2026-06-20): 前端先校验至少 1 个 member, 后端 Pydantic
    // min_length=1 兜底 (避免 dev DB 累积 0-member orphan team)
    if (!values.members || values.members.length === 0) {
      message.error("请至少添加 1 个 Worker 成员");
      return;
    }
    try {
      const res = await agentTeamApi.create({
        name: values.name,
        description: values.description,
        manager_agent_id: values.manager_agent_id,
        route_policy: values.route_policy,
        aggregator_prompt: values.aggregator_prompt,
        is_active: true,
        members: (values.members || []).map((m: any) => ({
          agent_id: m.agent_id,
          role: m.role,
          priority: m.priority ?? 100,
          is_active: true,
        })),
      });
      if (res.data.code === 200) {
        message.success("创建成功");
        setCreateOpen(false);
        createForm.resetFields();
        fetchTeams();
      } else {
        message.error(res.data.message || "创建失败");
      }
    } catch (err: any) {
      message.error(err?.response?.data?.detail || "创建失败");
    }
  };

  const handleDelete = async (id: number) => {
    try {
      await agentTeamApi.remove(id);
      message.success("删除成功");
      fetchTeams();
    } catch (err) {
      message.error("删除失败");
    }
  };

  const handleAddMember = async (values: any) => {
    if (!detailTeam) return;
    try {
      const res = await agentTeamApi.addMember(detailTeam.id, {
        agent_id: values.agent_id,
        role: values.role,
        priority: values.priority ?? 100,
        is_active: true,
      });
      if (res.data.code === 200) {
        message.success("已添加成员");
        setAddMemberOpen(false);
        addMemberForm.resetFields();
        openDetail(detailTeam.id);
      } else {
        message.error(res.data.message || "添加失败");
      }
    } catch (err: any) {
      message.error(err?.response?.data?.detail || "添加失败");
    }
  };

  const handleRemoveMember = async (memberId: number) => {
    if (!detailTeam) return;
    try {
      await agentTeamApi.removeMember(detailTeam.id, memberId);
      message.success("已移除成员");
      openDetail(detailTeam.id);
    } catch (err) {
      message.error("移除失败");
    }
  };

  const openChat = (team: AgentTeamSummary) => {
    // 弹窗本体在 components/agent-team/TeamChatModal.tsx —— 它自己管对话
    // 列表 / 历史消息 / 执行流,这里只把「聊哪个团队」传过去。
    setChatTeam({
      id: team.id,
      name: team.name,
      manager_agent_id: team.manager_agent_id,
    });
    setChatOpen(true);
  };

  const columns: ColumnsType<AgentTeamSummary> = [
    { title: "ID", dataIndex: "id", key: "id", width: 60 },
    { title: "名称", dataIndex: "name", key: "name" },
    {
      title: "描述",
      dataIndex: "description",
      key: "description",
      ellipsis: true,
    },
    {
      title: "Manager Agent",
      // P0-4 (2026-06-20): 后端 outer-join agents.name, 这里显示名称,
      // fallback 到 "#<id>" 应对 agent 被删/corrupt 情况
      dataIndex: "manager_agent_name",
      key: "manager_agent_name",
      width: 180,
      render: (name: string | null, record: AgentTeamSummary) =>
        name ?? `#${record.manager_agent_id}`,
    },
    {
      title: "策略",
      dataIndex: "route_policy",
      key: "route_policy",
      width: 140,
      render: (p: RoutePolicy) => <Tag color="blue">{p}</Tag>,
    },
    {
      title: "成员数",
      dataIndex: "member_count",
      key: "member_count",
      width: 90,
    },
    {
      title: "状态",
      dataIndex: "is_active",
      key: "is_active",
      width: 80,
      render: (a) => (a ? "启用" : "禁用"),
    },
    {
      title: "操作",
      key: "action",
      width: 360,
      render: (_, record) => (
        <Space>
          <Button size="small" onClick={() => openChat(record)}>
            对话
          </Button>
          <Button size="small" onClick={() => openDetail(record.id)}>
            管理
          </Button>
          <Button
            size="small"
            onClick={() =>
              router.push(`/dashboard/agent/team/runs?team_id=${record.id}`)
            }
          >
            运行记录
          </Button>
          <Popconfirm title="确认删除?" onConfirm={() => handleDelete(record.id)}>
            <Button size="small" danger>
              删除
            </Button>
          </Popconfirm>
        </Space>
      ),
    },
  ];

  return (
    <div style={{ padding: 24 }}>
      <Card
        title={
          <Space>
            <TeamOutlined />
            <span>多代理团队 (Multi-Agent)</span>
          </Space>
        }
        extra={
          <Button
            type="primary"
            icon={<PlusOutlined />}
            onClick={() => {
              if (agents.length === 0) {
                message.warning("请先创建至少一个 Agent");
                return;
              }
              setCreateOpen(true);
            }}
          >
            创建团队
          </Button>
        }
      >
        <Table
          columns={columns}
          dataSource={teams}
          rowKey="id"
          loading={loading}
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
        />
      </Card>

      {/* Create modal */}
      <Modal
        title="创建多代理团队"
        open={createOpen}
        onCancel={() => {
          setCreateOpen(false);
          createForm.resetFields();
        }}
        footer={null}
        width={700}
      >
        <Form
          form={createForm}
          layout="vertical"
          onFinish={handleCreate}
          initialValues={{ route_policy: "manager_decides", members: [] }}
        >
          <Form.Item
            name="name"
            label="团队名称"
            rules={[{ required: true, message: "请输入团队名称" }]}
          >
            <Input placeholder="如: 客服三人组" />
          </Form.Item>
          <Form.Item name="description" label="描述">
            <TextArea rows={2} placeholder="团队用途描述" />
          </Form.Item>
          <Form.Item
            name="manager_agent_id"
            label="Manager Agent"
            rules={[{ required: true, message: "请选择 Manager Agent" }]}
          >
            <Select placeholder="选择负责调度与汇总的 Agent" showSearch optionFilterProp="children">
              {agents.map((a) => (
                <Select.Option key={a.id} value={a.id}>
                  {a.name} (#{a.id})
                </Select.Option>
              ))}
            </Select>
          </Form.Item>
          <Form.Item name="route_policy" label="路由策略">
            <Select options={ROUTE_POLICY_OPTIONS} />
          </Form.Item>
          <Form.Item name="aggregator_prompt" label="汇总 Prompt (可选)">
            <TextArea
              rows={3}
              placeholder="留空则使用 Manager Agent 自身进行汇总。模板中可使用 {workers} {user_message} {answers} 占位符。"
            />
          </Form.Item>
          <Form.List name="members">
            {(fields, { add, remove }) => (
              <>
                <div style={{ marginBottom: 8, fontWeight: 500 }}>Worker 成员</div>
                {fields.map((field) => (
                  <Space
                    key={field.key}
                    align="baseline"
                    style={{ display: "flex", marginBottom: 8 }}
                  >
                    <Form.Item
                      name={[field.name, "agent_id"]}
                      rules={[{ required: true, message: "请选择 Agent" }]}
                    >
                      <Select
                        placeholder="Worker Agent"
                        style={{ width: 220 }}
                        showSearch
                        optionFilterProp="children"
                      >
                        {agents.map((a) => (
                          <Select.Option key={a.id} value={a.id}>
                            {a.name} (#{a.id})
                          </Select.Option>
                        ))}
                      </Select>
                    </Form.Item>
                    <Form.Item name={[field.name, "role"]} initialValue="worker">
                      <Input placeholder="角色" style={{ width: 140 }} />
                    </Form.Item>
                    <Form.Item name={[field.name, "priority"]} initialValue={100}>
                      <Input type="number" placeholder="优先级" style={{ width: 100 }} />
                    </Form.Item>
                    <Button danger onClick={() => remove(field.name)} icon={<DeleteOutlined />} />
                  </Space>
                ))}
                <Button type="dashed" onClick={() => add()} block icon={<PlusOutlined />}>
                  添加 Worker
                </Button>
              </>
            )}
          </Form.List>
          <Form.Item style={{ marginTop: 16 }}>
            <Space>
              <Button type="primary" htmlType="submit">
                创建
              </Button>
              <Button onClick={() => setCreateOpen(false)}>取消</Button>
            </Space>
          </Form.Item>
        </Form>
      </Modal>

      {/* Detail / manage modal */}
      <Modal
        title={detailTeam ? `团队详情: ${detailTeam.name}` : "团队详情"}
        open={detailOpen}
        onCancel={() => setDetailOpen(false)}
        footer={null}
        width={800}
      >
        {detailLoading ? (
          <div style={{ textAlign: "center", padding: 48 }}>
            <Spin />
          </div>
        ) : detailTeam ? (
          <Tabs
            items={[
              {
                key: "info",
                label: "基本信息",
                children: (
                  <Space direction="vertical" style={{ width: "100%" }}>
                    <div>
                      <b>描述：</b>
                      {detailTeam.description || "无"}
                    </div>
                    <div>
                      <b>Manager Agent ID：</b>
                      {detailTeam.manager_agent_id}
                    </div>
                    <div>
                      <b>路由策略：</b>
                      <Tag color="blue">{detailTeam.route_policy}</Tag>
                    </div>
                    <div>
                      <b>状态：</b>
                      {detailTeam.is_active ? "启用" : "禁用"}
                    </div>
                    <div>
                      <b>创建时间：</b>
                      {detailTeam.created_at}
                    </div>
                  </Space>
                ),
              },
              {
                key: "members",
                label: `成员 (${detailTeam.members?.length || 0})`,
                children: (
                  <Space direction="vertical" style={{ width: "100%" }}>
                    <Button
                      type="dashed"
                      icon={<PlusOutlined />}
                      onClick={() => setAddMemberOpen(true)}
                    >
                      添加成员
                    </Button>
                    {(!detailTeam.members || detailTeam.members.length === 0) ? (
                      <Empty description="暂无成员" />
                    ) : (
                      <List
                        dataSource={detailTeam.members}
                        renderItem={(m) => (
                          <List.Item
                            actions={[
                              <Popconfirm
                                key="del"
                                title="移除该成员?"
                                onConfirm={() => handleRemoveMember(m.id)}
                              >
                                <Button size="small" danger>
                                  移除
                                </Button>
                              </Popconfirm>,
                            ]}
                          >
                            <List.Item.Meta
                              avatar={<Avatar icon={<RobotOutlined />} />}
                              title={
                                <Space>
                                  <span>
                                    {m.agent_name || `Agent #${m.agent_id}`}
                                  </span>
                                  <Tag>{m.role}</Tag>
                                  <Tag color="purple">priority={m.priority}</Tag>
                                </Space>
                              }
                              description={`member_id=${m.id} agent_id=${m.agent_id}`}
                            />
                          </List.Item>
                        )}
                      />
                    )}
                  </Space>
                ),
              },
            ]}
          />
        ) : (
          <Empty description="未找到团队" />
        )}
      </Modal>

      {/* Add member modal */}
      <Modal
        title="添加 Worker 成员"
        open={addMemberOpen}
        onCancel={() => setAddMemberOpen(false)}
        footer={null}
      >
        <Form
          form={addMemberForm}
          layout="vertical"
          onFinish={handleAddMember}
          initialValues={{ role: "worker", priority: 100 }}
        >
          <Form.Item
            name="agent_id"
            label="Worker Agent"
            rules={[{ required: true, message: "请选择 Worker Agent" }]}
          >
            <Select placeholder="选择 Agent" showSearch optionFilterProp="children">
              {agents.map((a) => (
                <Select.Option key={a.id} value={a.id}>
                  {a.name} (#{a.id})
                </Select.Option>
              ))}
            </Select>
          </Form.Item>
          <Form.Item name="role" label="角色">
            <Input placeholder="worker / researcher / writer ..." />
          </Form.Item>
          <Form.Item name="priority" label="优先级">
            <Input type="number" min={0} />
          </Form.Item>
          <Form.Item>
            <Space>
              <Button type="primary" htmlType="submit">
                添加
              </Button>
              <Button onClick={() => setAddMemberOpen(false)}>取消</Button>
            </Space>
          </Form.Item>
        </Form>
      </Modal>

      {/* Chat modal —— 实现见 components/agent-team/TeamChatModal.tsx */}
      <TeamChatModal
        open={chatOpen}
        team={chatTeam}
        managerAgent={
          chatTeam
            ? agents.find((a) => a.id === chatTeam.manager_agent_id)
            : undefined
        }
        onClose={() => setChatOpen(false)}
      />
    </div>
  );
}
