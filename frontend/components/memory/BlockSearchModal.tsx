"use client";

// frontend/components/memory/BlockSearchModal.tsx
// S4(2026-12-17 虚拟上下文方案 · 提案 D)—— 分层记忆的召回检索弹窗。
//
// 用途:**调试 / 答疑**「agent 为什么召回了这条记忆」—— 后端返回每条
// 命中的四个分项(相关性 / 重要度 / 新鲜度 / 综合分),这里把它们摊开
// 显示,维护者能一眼看出是打分问题还是数据问题。
//
// ⚠️ 这**不是**给模型用的 `memory_search` 工具 —— 方案里明确否掉了
// 「给 agent 一个搜索记忆的工具」(会让模型拿到自己记忆的检索权,等于
// 把 scope 隔离和信任边界让渡出去)。这里是人看的。
//
// scope_key 后端**必填**(`/memory/blocks/search` 的 `scope_key: str = Query(...)`),
// 且 `scope=user` 时必须等于当前用户 id(否则 403)。

import { useEffect, useState } from "react";
import {
  Alert,
  Button,
  Empty,
  Form,
  Input,
  InputNumber,
  Modal,
  Select,
  Table,
  Tag,
} from "antd";
import type { ColumnsType } from "antd/es/table";
import {
  MEMORY_BLOCK_TYPE_LABEL,
  MEMORY_SCOPE_OPTIONS,
  getCurrentUserId,
} from "@/lib/memory-blocks";
import type {
  MemoryBlockScope,
  MemoryBlockSearchHit,
  MemoryBlockSearchResult,
} from "@/types/memory_block";

const { TextArea } = Input;

interface BlockSearchModalProps {
  open: boolean;
  loading?: boolean;
  result?: MemoryBlockSearchResult | null;
  onCancel: () => void;
  onSearch: (params: {
    scope: MemoryBlockScope;
    scope_key: string;
    query: string;
    top_k: number;
  }) => void;
}

const SCOPE_OPTIONS = MEMORY_SCOPE_OPTIONS;

export default function BlockSearchModal({
  open,
  loading,
  result,
  onCancel,
  onSearch,
}: BlockSearchModalProps) {
  const [form] = Form.useForm();
  const [scope, setScope] = useState<MemoryBlockScope>("agent");

  useEffect(() => {
    if (open) {
      form.resetFields();
      form.setFieldsValue({ scope: "agent", query: "", top_k: 5 });
      setScope("agent");
    }
  }, [open, form]);

  const columns: ColumnsType<MemoryBlockSearchHit> = [
    {
      title: "块",
      dataIndex: ["block", "id"],
      key: "id",
      width: 70,
      render: (_: unknown, row) => (
        <span>
          <Tag color="blue">#{row.block_id}</Tag>
        </span>
      ),
    },
    {
      title: "标签",
      dataIndex: ["block", "label"],
      key: "label",
      width: 120,
    },
    {
      title: "类型",
      dataIndex: ["block", "block_type"],
      key: "block_type",
      width: 110,
      render: (t: string) => (
        <Tag>{MEMORY_BLOCK_TYPE_LABEL[t] || t}</Tag>
      ),
    },
    {
      title: "内容",
      dataIndex: ["block", "content"],
      key: "content",
      ellipsis: true,
      render: (c: string) => (
        <span title={c} style={{ fontSize: 12 }}>
          {c}
        </span>
      ),
    },
    {
      title: "综合分",
      dataIndex: "score",
      key: "score",
      width: 80,
      render: (s: number) => Number(s).toFixed(3),
    },
    {
      title: "相关性",
      dataIndex: "relevance",
      key: "relevance",
      width: 80,
      render: (s: number) => Number(s).toFixed(3),
    },
    {
      title: "重要度",
      dataIndex: "importance",
      key: "importance",
      width: 80,
      render: (s: number) => Number(s).toFixed(3),
    },
    {
      title: "新鲜度",
      dataIndex: "recency",
      key: "recency",
      width: 80,
      render: (s: number) => Number(s).toFixed(3),
    },
  ];

  return (
    <Modal
      title="召回检索"
      open={open}
      onCancel={onCancel}
      footer={null}
      width={900}
      destroyOnHidden
    >
      <Alert
        type="info"
        showIcon
        style={{ marginBottom: 16 }}
        message="这是给人看的调试视图"
        description="回答「agent 为什么召回了这条记忆」—— 每个分项(相关性 / 重要度 / 新鲜度)都摊开显示。它不是给模型用的搜索工具。"
      />
      <Form
        form={form}
        layout="inline"
        style={{ marginBottom: 16 }}
        onFinish={(values) => {
          let scopeKey: string = String(values.scope_key ?? "").trim();
          // scope=user 时后端强制当前用户 id —— 前端补上,免得 403。
          if (values.scope === "user" && !scopeKey) {
            scopeKey = String(getCurrentUserId() ?? "");
          }
          onSearch({
            scope: values.scope,
            scope_key: scopeKey,
            query: values.query ?? "",
            top_k: values.top_k ?? 5,
          });
        }}
      >
        <Form.Item name="scope" label="作用域">
          <Select
            options={SCOPE_OPTIONS}
            style={{ width: 160 }}
            onChange={(v) => setScope(v)}
          />
        </Form.Item>
        <Form.Item
          name="scope_key"
          label="作用域标识"
          rules={[
            {
              required: scope !== "user",
              message: "检索必须限定作用域",
            },
          ]}
        >
          <Input
            style={{ width: 160 }}
            placeholder={scope === "user" ? "默认当前用户" : "必填"}
          />
        </Form.Item>
        <Form.Item name="query" label="查询">
          <Input style={{ width: 180 }} placeholder="查询文本(可空)" />
        </Form.Item>
        <Form.Item name="top_k" label="top_k">
          <InputNumber style={{ width: 90 }} min={1} max={50} />
        </Form.Item>
        <Form.Item>
          <Button type="primary" htmlType="submit">
            检索
          </Button>
        </Form.Item>
      </Form>

      <Table
        size="small"
        rowKey="block_id"
        loading={loading}
        columns={columns}
        dataSource={result?.hits ?? []}
        pagination={false}
        locale={{
          emptyText: (
            <Empty
              image={Empty.PRESENTED_IMAGE_SIMPLE}
              description="没有命中记忆"
            />
          ),
        }}
      />

      {result?.citation_ids?.length ? (
        <div style={{ marginTop: 12, fontSize: 12, color: "rgba(0,0,0,0.45)" }}>
          引用契约:答案里可以用{" "}
          {result.citation_ids.map((id) => `[记忆#${id}]`).join(" ")} 引用这些记忆。
        </div>
      ) : null}
    </Modal>
  );
}
