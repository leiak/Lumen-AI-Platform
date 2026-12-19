// frontend/components/skills/SkillVersionDrawer.tsx
// P2-4 — 技能版本历史 + 依赖边的 UI。
//
// 两个页签:
//   1. 版本历史 —— 后端只增不删,回滚是"把旧正文写成新版本"。
//   2. 依赖     —— 前置技能 + 钉住的版本;前置升版后钉子变"陈旧",
//                  刻意不自动重钉,由人显式点「重新钉版」。
//
// 错误一律用内联 Alert 呈现 —— 本项目没有 antd 的 <App> provider,
// 静态 message 在 Next.js 15 并发渲染下经常不显示(见 memory 里的 antd 坑)。
"use client";

import { useCallback, useEffect, useState } from "react";
import {
  Alert,
  App,
  Button,
  Drawer,
  Empty,
  Popconfirm,
  Select,
  Space,
  Table,
  Tabs,
  Tag,
  Typography,
} from "antd";
import { HistoryOutlined, RollbackOutlined } from "@ant-design/icons";
import type { ColumnsType } from "antd/es/table";

import { skillVersionApi } from "@/services/skillVersions";
import type { SkillDependency, SkillVersion } from "@/services/skillVersions";

const { Text, Paragraph } = Typography;

/** 抽屉里要展示的技能最小信息集。 */
export interface VersionDrawerSkill {
  id: number;
  name: string;
  version: string;
}

/** 候选前置技能(父组件已经拿到了全量技能列表,直接传进来省一次请求)。 */
export interface CandidateSkill {
  id: number;
  name: string;
  version: string;
}

interface SkillVersionDrawerProps {
  open: boolean;
  skill: VersionDrawerSkill | null;
  /** 可选的前置技能候选;不给就只能看和重钉,不能新声明依赖。 */
  candidates?: CandidateSkill[];
  onClose: () => void;
  /** 回滚 / 改依赖之后回调 —— 父组件刷新列表。 */
  onChanged?: () => void;
}

export function SkillVersionDrawer({
  open,
  skill,
  candidates = [],
  onClose,
  onChanged,
}: SkillVersionDrawerProps) {
  // antd v5 + Next.js 15:静态 `import { message }` 常不渲染 —— 用
  // App.useApp() 拿上下文里的 message(dashboard/layout.tsx 已包 <App>)。
  const { message } = App.useApp();
  const [versions, setVersions] = useState<SkillVersion[]>([]);
  const [deps, setDeps] = useState<SkillDependency[]>([]);
  const [loading, setLoading] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [busy, setBusy] = useState(false);
  const [newDep, setNewDep] = useState<number | undefined>(undefined);

  const load = useCallback(async () => {
    if (!skill) return;
    setLoading(true);
    setError(null);
    try {
      const [vRes, dRes] = await Promise.all([
        skillVersionApi.listVersions(skill.id),
        skillVersionApi.listDependencies(skill.id),
      ]);
      setVersions(vRes.data?.data ?? []);
      setDeps(dRes.data?.data ?? []);
    } catch (e: any) {
      setError(
        e?.response?.data?.detail || e?.message || "加载版本 / 依赖失败",
      );
    } finally {
      setLoading(false);
    }
  }, [skill]);

  useEffect(() => {
    if (open && skill) {
      setNewDep(undefined);
      load();
    }
  }, [open, skill, load]);

  const handleRollback = async (version: string) => {
    if (!skill) return;
    setBusy(true);
    setError(null);
    try {
      await skillVersionApi.rollback(skill.id, version, `回滚到 ${version}`);
      message.success(`已回滚到 ${version}`);
      await load();
      onChanged?.();
    } catch (e: any) {
      setError(e?.response?.data?.detail || e?.message || "回滚失败");
    } finally {
      setBusy(false);
    }
  };

  const handleRepin = async (dependsOnSkillId: number) => {
    if (!skill) return;
    setBusy(true);
    setError(null);
    try {
      await skillVersionApi.repin(skill.id, dependsOnSkillId);
      message.success("已重新钉版");
      await load();
      onChanged?.();
    } catch (e: any) {
      setError(e?.response?.data?.detail || e?.message || "重新钉版失败");
    } finally {
      setBusy(false);
    }
  };

  const handleDeclare = async () => {
    if (!skill || newDep === undefined) return;
    setBusy(true);
    setError(null);
    try {
      await skillVersionApi.declareDependency(skill.id, newDep);
      message.success("依赖已声明");
      setNewDep(undefined);
      await load();
      onChanged?.();
    } catch (e: any) {
      setError(e?.response?.data?.detail || e?.message || "声明依赖失败");
    } finally {
      setBusy(false);
    }
  };

  const handleDeleteDep = async (dependsOnSkillId: number) => {
    if (!skill) return;
    setBusy(true);
    setError(null);
    try {
      await skillVersionApi.deleteDependency(skill.id, dependsOnSkillId);
      message.success("依赖已删除");
      await load();
      onChanged?.();
    } catch (e: any) {
      setError(e?.response?.data?.detail || e?.message || "删除依赖失败");
    } finally {
      setBusy(false);
    }
  };

  const versionColumns: ColumnsType<SkillVersion> = [
    {
      title: "版本",
      dataIndex: "version",
      key: "version",
      width: 110,
      render: (v: string, row) => (
        <Space direction="vertical" size={0}>
          <Tag color={row.version === skill?.version ? "blue" : "default"}>
            {v}
          </Tag>
          {row.version === skill?.version && (
            <Text type="secondary" style={{ fontSize: 12 }}>
              当前
            </Text>
          )}
        </Space>
      ),
    },
    {
      title: "变更说明",
      dataIndex: "change_note",
      key: "change_note",
      render: (note?: string | null) => note || <Text type="secondary">—</Text>,
    },
    {
      title: "时间",
      dataIndex: "created_at",
      key: "created_at",
      width: 170,
      render: (t: string) => (t ? new Date(t).toLocaleString("zh-CN") : "—"),
    },
    {
      title: "操作",
      key: "action",
      width: 110,
      render: (_, row) =>
        row.version === skill?.version ? (
          <Text type="secondary">—</Text>
        ) : (
          <Popconfirm
            title={`回滚到 ${row.version}?`}
            description="历史不删 —— 会写成新版本,可再退回来。"
            onConfirm={() => handleRollback(row.version)}
          >
            <Button size="small" icon={<RollbackOutlined />} loading={busy}>
              回滚
            </Button>
          </Popconfirm>
        ),
    },
  ];

  const depColumns: ColumnsType<SkillDependency> = [
    {
      title: "前置技能",
      dataIndex: "depends_on_skill_id",
      key: "depends_on_skill_id",
      render: (id: number) => {
        const c = candidates.find((x) => x.id === id);
        return c ? (
          <Space direction="vertical" size={0}>
            <Text>{c.name}</Text>
            <Text type="secondary" style={{ fontSize: 12 }}>
              #{id}
            </Text>
          </Space>
        ) : (
          <Text>#{id}</Text>
        );
      },
    },
    {
      title: "钉住的版本",
      dataIndex: "pinned_version",
      key: "pinned_version",
      width: 130,
      render: (v?: string | null) =>
        v ? <Tag>{v}</Tag> : <Text type="secondary">未钉</Text>,
    },
    {
      title: "前置当前版本",
      dataIndex: "current_version",
      key: "current_version",
      width: 130,
      render: (v?: string | null) =>
        v ? <Tag>{v}</Tag> : <Text type="secondary">—</Text>,
    },
    {
      title: "状态",
      dataIndex: "stale",
      key: "stale",
      width: 100,
      render: (stale: boolean) =>
        stale ? (
          <Tag color="orange">钉子陈旧</Tag>
        ) : (
          <Tag color="green">最新</Tag>
        ),
    },
    {
      title: "操作",
      key: "action",
      width: 170,
      render: (_, row) => (
        <Space size={4}>
          <Button
            size="small"
            disabled={!row.stale}
            loading={busy}
            onClick={() => handleRepin(row.depends_on_skill_id)}
          >
            重新钉版
          </Button>
          <Popconfirm
            title="删除这条依赖?"
            onConfirm={() => handleDeleteDep(row.depends_on_skill_id)}
          >
            <Button size="small" danger loading={busy}>
              删除
            </Button>
          </Popconfirm>
        </Space>
      ),
    },
  ];

  const depOptions = candidates
    .filter((c) => c.id !== skill?.id)
    .filter((c) => !deps.some((d) => d.depends_on_skill_id === c.id))
    .map((c) => ({ value: c.id, label: `${c.name} (v${c.version})` }));

  return (
    <Drawer
      title={
        <Space>
          <HistoryOutlined />
          <span>{skill ? `${skill.name} · 版本与依赖` : "版本与依赖"}</span>
        </Space>
      }
      width={760}
      open={open}
      onClose={onClose}
      destroyOnHidden
    >
      {error && (
        <Alert
          type="error"
          showIcon
          message={error}
          closable
          onClose={() => setError(null)}
          style={{ marginBottom: 12 }}
        />
      )}

      <Tabs
        items={[
          {
            key: "versions",
            label: `版本历史 (${versions.length})`,
            children: (
              <Table
                rowKey="id"
                size="small"
                columns={versionColumns}
                dataSource={versions}
                loading={loading}
                pagination={false}
                locale={{ emptyText: <Empty description="暂无历史版本" /> }}
                expandable={{
                  expandedRowRender: (row) => (
                    <Paragraph
                      style={{ marginBottom: 0, whiteSpace: "pre-wrap" }}
                      type="secondary"
                    >
                      {row.content || "(空内容)"}
                    </Paragraph>
                  ),
                }}
              />
            ),
          },
          {
            key: "dependencies",
            label: `依赖 (${deps.length})`,
            children: (
              <Space direction="vertical" size={12} style={{ width: "100%" }}>
                {depOptions.length > 0 && (
                  <Space wrap>
                    <Select
                      style={{ minWidth: 260 }}
                      placeholder="选择要依赖的前置技能"
                      value={newDep}
                      onChange={setNewDep}
                      options={depOptions}
                      showSearch
                      optionFilterProp="label"
                    />
                    <Button
                      type="primary"
                      disabled={newDep === undefined}
                      loading={busy}
                      onClick={handleDeclare}
                    >
                      声明依赖
                    </Button>
                  </Space>
                )}
                <Table
                  rowKey="depends_on_skill_id"
                  size="small"
                  columns={depColumns}
                  dataSource={deps}
                  loading={loading}
                  pagination={false}
                  locale={{ emptyText: <Empty description="暂无依赖" /> }}
                />
              </Space>
            ),
          },
        ]}
      />
    </Drawer>
  );
}

export default SkillVersionDrawer;
