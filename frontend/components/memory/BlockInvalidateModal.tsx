"use client";

// frontend/components/memory/BlockInvalidateModal.tsx
// S4(2026-12-17 虚拟上下文方案 · 提案 D)—— 标记一条记忆失效(**不删行**)。
//
// 课程 lesson 08 / 09:记忆自相矛盾时,正确做法是"标记失效"而不是"删除"
// —— 旧版本留档可审计,出了问题能回看当时 agent 到底记住了什么。
// 所以这个弹窗的按钮文案是"标记失效",不是"删除"。

import { useEffect } from "react";
import { Alert, Form, Input, Modal } from "antd";
import type { MemoryBlock } from "@/types/memory_block";

const { TextArea } = Input;

interface BlockInvalidateModalProps {
  open: boolean;
  /** 被操作的记忆块 —— 用来在弹窗里回显是哪一条。 */
  block: MemoryBlock | null;
  submitting?: boolean;
  onCancel: () => void;
  onConfirm: (blockId: number, reason: string) => Promise<void> | void;
}

export default function BlockInvalidateModal({
  open,
  block,
  submitting,
  onCancel,
  onConfirm,
}: BlockInvalidateModalProps) {
  const [form] = Form.useForm<{ reason: string }>();

  useEffect(() => {
    if (open) {
      form.resetFields();
      form.setFieldsValue({ reason: "" });
    }
  }, [open, form]);

  return (
    <Modal
      title="标记记忆失效"
      open={open}
      onCancel={onCancel}
      okText="标记失效"
      cancelText="取消"
      confirmLoading={submitting}
      okButtonProps={{ danger: true }}
      destroyOnHidden
      onOk={async () => {
        try {
          const values = await form.validateFields();
          if (block) await onConfirm(block.id, values.reason || "");
        } catch {
          // antd Form 校验失败 —— 字段红字已经提示了。
        }
      }}
    >
      <Alert
        type="warning"
        showIcon
        style={{ marginBottom: 16 }}
        message="这条记忆将被标记为失效,但不会被删除"
        description="行还在库里,仍然可审计;失效后它不会再被召回。"
      />
      {block ? (
        <div style={{ marginBottom: 12 }}>
          <div>
            <strong>{block.label}</strong>
            <span style={{ marginLeft: 8, color: "rgba(0,0,0,0.45)" }}>
              #{block.id} · v{block.version}
            </span>
          </div>
          <div
            style={{
              marginTop: 6,
              maxHeight: 120,
              overflow: "auto",
              whiteSpace: "pre-wrap",
              background: "rgba(0,0,0,0.03)",
              padding: 8,
              borderRadius: 4,
            }}
          >
            {block.content}
          </div>
        </div>
      ) : null}
      <Form form={form} layout="vertical" preserve={false}>
        <Form.Item label="失效原因" name="reason">
          <TextArea
            rows={3}
            placeholder="例如:与新事实矛盾(用户已换门店)"
            maxLength={500}
            showCount
          />
        </Form.Item>
      </Form>
    </Modal>
  );
}
