"use client";

// frontend/components/memory/BlockDetailDrawer.tsx
// S4(2026-12-17 虚拟上下文方案 · 提案 D)—— 单条记忆块的详情抽屉。
//
// 回答三个问题:
//   1. 这条记忆现在是什么?(正文 + 状态)
//   2. 它是怎么变成现在这样的?(版本链 —— 旧版本留档可审计)
//   3. 它是从哪来的?(来源引用 —— session_id / turn_id / source / content_ref)
//
// 版本链是 **前端派生** 的:同一条 (scope, scope_key, label, block_type)
// 的所有行按 version 倒序。后端没有"按 label 取历史"的接口,而列表
// 接口本来就返回了全部版本(含失效 / 被取代的),前端过滤一下就够 ——
// 不为了一个管理页去动后端契约(H4)。

import {
  Button,
  Descriptions,
  Drawer,
  Empty,
  List,
  Space,
  Tag,
  Tooltip,
  Typography,
} from "antd";
import { StopOutlined } from "@ant-design/icons";
import {
  MEMORY_BLOCK_SCOPE_LABEL,
  MEMORY_BLOCK_STATUS_COLOR,
  MEMORY_BLOCK_STATUS_LABEL,
  MEMORY_BLOCK_TYPE_COLOR,
  MEMORY_BLOCK_TYPE_LABEL,
  memoryBlockStatus,
  versionChain,
} from "@/lib/memory-blocks";
import type { MemoryBlock } from "@/types/memory_block";

const { Paragraph, Text } = Typography;

interface BlockDetailDrawerProps {
  open: boolean;
  /** 当前查看的记忆块。 */
  block: MemoryBlock | null;
  /** 列表全量数据 —— 用来派生版本链。 */
  blocks: MemoryBlock[];
  onClose: () => void;
  /** 触发失效流程(真正的弹窗由父组件持有)。 */
  onInvalidate: (block: MemoryBlock) => void;
}

function formatTime(value: string | null): string {
  if (!value) return "—";
  const d = new Date(value);
  if (Number.isNaN(d.getTime())) return value;
  return d.toLocaleString();
}

export default function BlockDetailDrawer({
  open,
  block,
  blocks,
  onClose,
  onInvalidate,
}: BlockDetailDrawerProps) {
  const status = block ? memoryBlockStatus(block) : "active";
  const versions = block ? versionChain(blocks, block) : [];
  const isActive = status === "active";

  return (
    <Drawer
      title={
        block ? (
          <Space>
            <span>记忆块 #{block.id}</span>
            <Tag color={MEMORY_BLOCK_TYPE_COLOR[block.block_type] || "default"}>
              {MEMORY_BLOCK_TYPE_LABEL[block.block_type] || block.block_type}
            </Tag>
            <Tag color={MEMORY_BLOCK_STATUS_COLOR[status]}>
              {MEMORY_BLOCK_STATUS_LABEL[status]}
            </Tag>
          </Space>
        ) : (
          "记忆块详情"
        )
      }
      width={640}
      open={open}
      onClose={onClose}
      destroyOnHidden
      extra={
        block && isActive ? (
          <Tooltip title="标记失效(不删除行,留档可审计)">
            <Button
              danger
              size="small"
              icon={<StopOutlined />}
              onClick={() => onInvalidate(block)}
            >
              标记失效
            </Button>
          </Tooltip>
        ) : null
      }
    >
      {block ? (
        <div>
          <Descriptions column={1} size="small" bordered>
            <Descriptions.Item label="标签">{block.label}</Descriptions.Item>
            <Descriptions.Item label="作用域">
              {MEMORY_BLOCK_SCOPE_LABEL[block.scope] || block.scope}
              {block.scope_key ? ` · ${block.scope_key}` : ""}
            </Descriptions.Item>
            <Descriptions.Item label="版本">v{block.version}</Descriptions.Item>
            <Descriptions.Item label="重要度">{block.importance}</Descriptions.Item>
            <Descriptions.Item label="创建时间">
              {formatTime(block.created_at)}
            </Descriptions.Item>
            {block.description ? (
              <Descriptions.Item label="说明">{block.description}</Descriptions.Item>
            ) : null}
            {block.invalidated_at ? (
              <Descriptions.Item label="失效时间">
                {formatTime(block.invalidated_at)}
              </Descriptions.Item>
            ) : null}
            {block.invalidated_reason ? (
              <Descriptions.Item label="失效原因">
                {block.invalidated_reason}
              </Descriptions.Item>
            ) : null}
            {block.superseded_by ? (
              <Descriptions.Item label="被取代于">
                #{block.superseded_by}
              </Descriptions.Item>
            ) : null}
          </Descriptions>

          <Paragraph style={{ marginTop: 20, marginBottom: 8 }} strong>
            正文
          </Paragraph>
          <div
            style={{
              whiteSpace: "pre-wrap",
              background: "rgba(0,0,0,0.03)",
              padding: 12,
              borderRadius: 4,
            }}
            data-testid="memory-block-content"
          >
            {block.content}
          </div>

          <Paragraph style={{ marginTop: 20, marginBottom: 8 }} strong>
            版本链 ({versions.length})
          </Paragraph>
          {versions.length <= 1 ? (
            <Empty
              image={Empty.PRESENTED_IMAGE_SIMPLE}
              description="这是该记忆的第一个版本"
            />
          ) : (
            <List
              size="small"
              bordered
              dataSource={versions}
              renderItem={(v) => {
                const vStatus = memoryBlockStatus(v);
                return (
                  <List.Item
                    key={v.id}
                    extra={
                      <Tag color={MEMORY_BLOCK_STATUS_COLOR[vStatus]}>
                        {MEMORY_BLOCK_STATUS_LABEL[vStatus]}
                      </Tag>
                    }
                  >
                    <List.Item.Meta
                      title={
                        <Space>
                          <Text strong>v{v.version}</Text>
                          <Text type="secondary">#{v.id}</Text>
                        </Space>
                      }
                      description={
                        <div
                          style={{
                            maxHeight: 60,
                            overflow: "hidden",
                            whiteSpace: "pre-wrap",
                          }}
                        >
                          {v.content}
                        </div>
                      }
                    />
                  </List.Item>
                );
              }}
            />
          )}

          <Paragraph style={{ marginTop: 20, marginBottom: 8 }} strong>
            来源引用
          </Paragraph>
          <Descriptions column={1} size="small">
            <Descriptions.Item label="写入者">
              {block.source}
            </Descriptions.Item>
            <Descriptions.Item label="会话 / 轮次">
              {block.session_id ?? "—"} / {block.turn_id ?? "—"}
            </Descriptions.Item>
            <Descriptions.Item label="外置产物">
              {block.content_ref || "—"}
            </Descriptions.Item>
          </Descriptions>
        </div>
      ) : (
        <Empty description="未选择记忆块" />
      )}
    </Drawer>
  );
}
