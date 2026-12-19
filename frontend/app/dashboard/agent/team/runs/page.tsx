// frontend/app/dashboard/agent/team/runs/page.tsx
// P2-5 — 团队运行记录页(后端 /agent-teams/{tid}/runs 那条线的前端入口)。
//
// 旧的多智能体交互在 /dashboard/agent/team 的聊天弹窗里,走的是
// POST /agent-teams/{id}/chat(一次性、无流式、不能人工审批、没有
// checkpoint)。那条链已在 sunset 日历上(2027-01-31)。
//
// 本页对应的新链路:建 run → 订阅 SSE 执行流 → HiTL 审批 → 时间旅行。

"use client";

import { Suspense, useEffect, useMemo, useState } from "react";
import { Card, Select, Space, Typography } from "antd";
import { HistoryOutlined } from "@ant-design/icons";
import { useRouter, useSearchParams } from "next/navigation";

import { agentTeamApi, type AgentTeamSummary } from "@/services/agentTeam";
import TeamRunsPanel from "@/components/agent-team/TeamRunsPanel";

const { Text } = Typography;

function AgentTeamRunsPageContent() {
  const router = useRouter();
  const searchParams = useSearchParams();
  const teamIdParam = searchParams.get("team_id");

  const [teams, setTeams] = useState<AgentTeamSummary[]>([]);
  const [teamId, setTeamId] = useState<number | null>(
    teamIdParam ? Number(teamIdParam) : null,
  );

  useEffect(() => {
    agentTeamApi
      .list(1, 100)
      .then((res) => setTeams(res.data.data || []))
      .catch(() => {
        // 团队列表拉不到时选择器就是空的,不影响 URL 里指定的团队
      });
  }, []);

  // URL 里的 team_id 变化时(比如从团队列表页跳过来)同步到本地 state
  useEffect(() => {
    if (teamIdParam) setTeamId(Number(teamIdParam));
  }, [teamIdParam]);

  const teamName = useMemo(
    () => teams.find((t) => t.id === teamId)?.name,
    [teams, teamId],
  );

  const handleTeamChange = (value: number) => {
    setTeamId(value);
    router.replace(`/dashboard/agent/team/runs?team_id=${value}`);
  };

  return (
    <div style={{ padding: 24 }}>
      <Card
        title={
          <Space>
            <HistoryOutlined />
            <span>团队运行记录</span>
          </Space>
        }
        extra={
          <Space>
            <Text type="secondary">团队</Text>
            <Select
              style={{ minWidth: 220 }}
              placeholder="选择团队"
              value={teamId ?? undefined}
              onChange={handleTeamChange}
              showSearch
              optionFilterProp="children"
            >
              {teams.map((t) => (
                <Select.Option key={t.id} value={t.id}>
                  {t.name} (#{t.id})
                </Select.Option>
              ))}
            </Select>
          </Space>
        }
      >
        {teamId ? (
          <TeamRunsPanel teamId={teamId} teamName={teamName} />
        ) : (
          <div style={{ padding: 48, textAlign: "center", color: "#999" }}>
            请先选择一个团队
          </div>
        )}
      </Card>
    </div>
  );
}

// `useSearchParams()` 必须在 Suspense 边界内使用 —— 否则 next build 的静态
// 预渲染阶段直接报 "useSearchParams() should be wrapped in a suspense
// boundary",整个生产构建失败(同 workflow/designer/page.tsx 的做法)。
export default function AgentTeamRunsPage() {
  return (
    <Suspense fallback={<div style={{ padding: 24 }}>加载中...</div>}>
      <AgentTeamRunsPageContent />
    </Suspense>
  );
}
