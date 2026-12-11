"use client";

// 首页 — 内容生产工作台视角。
// 只展示真实数据: 内容对象的四个关键计数 + 最近内容列表。
// (旧版写死的 recentActivities / 四张功能卡 / href="#" 查看更多已删除)

import { useEffect, useState } from "react";
import { useRouter } from "next/navigation";
import {
  Card,
  Col,
  Empty,
  List,
  Row,
  Space,
  Spin,
  Statistic,
  Tag,
  Typography,
  message,
} from "antd";
import {
  AuditOutlined,
  BookOutlined,
  ClockCircleOutlined,
  EditOutlined,
  FileTextOutlined,
  RobotOutlined,
  SendOutlined,
  ShareAltOutlined,
} from "@ant-design/icons";
import {
  CONTENT_STATUS_COLOR,
  CONTENT_STATUS_LABEL,
  listContentItems,
} from "@/services/content";
import type { ContentItemListRow, ContentStatus } from "@/services/content";

const { Title, Text } = Typography;

const QUICK_LINKS = [
  { label: "公众号草稿", icon: <SendOutlined />, path: "/dashboard/wx-publisher/drafts" },
  { label: "工作流", icon: <ShareAltOutlined />, path: "/dashboard/workflow" },
  { label: "知识库", icon: <BookOutlined />, path: "/dashboard/knowledge" },
  { label: "AI Agent", icon: <RobotOutlined />, path: "/dashboard/agent" },
];

const COUNTERS: { key: ContentStatus; title: string; icon: React.ReactNode }[] = [
  { key: "draft", title: "草稿", icon: <EditOutlined /> },
  { key: "review", title: "待审核", icon: <AuditOutlined /> },
  { key: "scheduled", title: "待发布", icon: <ClockCircleOutlined /> },
  { key: "published", title: "已发布", icon: <FileTextOutlined /> },
];

export default function DashboardPage() {
  const router = useRouter();
  const [loading, setLoading] = useState(true);
  const [counts, setCounts] = useState<Record<string, number>>({});
  const [recent, setRecent] = useState<ContentItemListRow[]>([]);

  useEffect(() => {
    const load = async () => {
      try {
        const [recentRes, ...countRes] = await Promise.all([
          listContentItems({ page: 1, page_size: 8 }),
          ...COUNTERS.map((c) =>
            listContentItems({ status: c.key, page: 1, page_size: 1 })
          ),
        ]);
        const next: Record<string, number> = {};
        COUNTERS.forEach((c, i) => {
          next[c.key] = countRes[i]?.total ?? 0;
        });
        setCounts(next);
        setRecent(recentRes.items);
      } catch {
        message.error("获取内容数据失败，请稍后重试");
      } finally {
        setLoading(false);
      }
    };
    void load();
  }, []);

  return (
    <div style={{ padding: 24 }}>
      <Title level={2} style={{ marginBottom: 4 }}>
        内容生产工作台
      </Title>
      <Text type="secondary">从选题到发布，统一管理内容的完整生命周期</Text>

      <Row gutter={16} style={{ marginTop: 24 }}>
        {COUNTERS.map((c) => (
          <Col span={6} key={c.key}>
            <Card>
              {loading ? (
                <Spin size="small" />
              ) : (
                <Statistic
                  title={c.title}
                  value={counts[c.key] ?? 0}
                  prefix={c.icon}
                />
              )}
            </Card>
          </Col>
        ))}
      </Row>

      <Row gutter={16} style={{ marginTop: 24 }}>
        <Col span={16}>
          <Card title="最近内容">
            {loading ? (
              <Spin />
            ) : recent.length === 0 ? (
              <Empty description="还没有内容，先创建一条内容开始生产" />
            ) : (
              <List
                itemLayout="horizontal"
                dataSource={recent}
                renderItem={(item) => (
                  <List.Item
                    extra={
                      <Space size={4}>
                        <Tag color={CONTENT_STATUS_COLOR[item.status]}>
                          {CONTENT_STATUS_LABEL[item.status]}
                        </Tag>
                        <Text type="secondary" style={{ fontSize: 12 }}>
                          {item.updated_at
                            ? new Date(item.updated_at).toLocaleString()
                            : ""}
                        </Text>
                      </Space>
                    }
                  >
                    <List.Item.Meta
                      title={item.title || "（无标题）"}
                      description={item.topic || (item.content_type === "video" ? "视频" : "图文")}
                    />
                  </List.Item>
                )}
              />
            )}
          </Card>
        </Col>
        <Col span={8}>
          <Card title="快捷入口">
            <Row gutter={12}>
              {QUICK_LINKS.map((link) => (
                <Col span={12} key={link.path} style={{ marginBottom: 12 }}>
                  <Card
                    hoverable
                    size="small"
                    onClick={() => router.push(link.path)}
                    style={{ textAlign: "center" }}
                  >
                    <Space direction="vertical" size={4}>
                      {link.icon}
                      <span>{link.label}</span>
                    </Space>
                  </Card>
                </Col>
              ))}
            </Row>
          </Card>
        </Col>
      </Row>
    </div>
  );
}
