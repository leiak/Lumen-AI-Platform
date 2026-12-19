"use client";

// frontend/components/memory/BlockFormModal.tsx
// S4(2026-12-17 虚拟上下文方案 · 提案 D)—— 新增一条 **core** 记忆。
//
// **只支持 core**:core 是常驻层(信任级别等同 system prompt),用户能手动
// 改的也只有这一层 —— recall / archival 是从对话沉淀下来的事实,让用户
// 手写它们等于绕过"只做原始写"的纪律。
//
// ⚠️ core 是 **replace** 语义:同一个 (scope, scope_key, label) 的旧版本
// 会被取代,version +1(旧行留档可审计)。所以表单里必须把这条说清楚。

import { useEffect, useState } from "react";
import { Alert, Form, Input, InputNumber, Modal, Select } from "antd";
import { MEMORY_SCOPE_OPTIONS, scopeKeyRequired } from "@/lib/memory-blocks";
import type {
  MemoryBlockScope,
  MemoryBlockWritePayload,
} from "@/types/memory_block";

const { TextArea } = Input;

interface BlockFormModalProps {
  open: boolean;
  /** 预填作用域(用户在列表页选好的 scope / scope_key)。 */
  defaultScope?: MemoryBlockScope;
  defaultScopeKey?: string;
  onCancel: () => void;
  onSubmit: (payload: MemoryBlockWritePayload) => Promise<void> | void;
  submitting?: boolean;
}

export default function BlockFormModal({
  open,
  defaultScope,
  defaultScopeKey,
  onCancel,
  onSubmit,
  submitting,
}: BlockFormModalProps) {
  const [form] = Form.useForm<MemoryBlockWritePayload>();
  const [scope, setScope] = useState<MemoryBlockScope>(defaultScope ?? "agent");

  // 每次打开重置到默认值 —— 上一次填的半截内容不该留在里面。
  useEffect(() => {
    if (open) {
      form.resetFields();
      form.setFieldsValue({
        scope: defaultScope ?? "agent",
        scope_key: defaultScopeKey || undefined,
        block_type: "core",
        importance: 5,
      });
      setScope(defaultScope ?? "agent");
    }
  }, [open, defaultScope, defaultScopeKey, form]);

  return (
    <Modal
      title="新增 core 记忆"
      open={open}
      onCancel={onCancel}
      okText="保存"
      cancelText="取消"
      confirmLoading={submitting}
      destroyOnHidden
      width={640}
      onOk={async () => {
        try {
          const values = await form.validateFields();
          await onSubmit({ ...values, block_type: "core" });
        } catch {
          // antd Form 校验失败会自己显示红字,这里吞掉。
        }
      }}
    >
      <Alert
        type="warning"
        showIcon
        style={{ marginBottom: 16 }}
        message="core 是替换语义"
        description="同一个 (作用域, 作用域标识, 标签) 的旧版本会被本条取代,版本号 +1。旧版本不会被删除,仍然可审计。"
      />
      <Form form={form} layout="vertical" preserve={false}>
        <Form.Item
          label="作用域"
          name="scope"
          rules={[{ required: true, message: "请选择作用域" }]}
        >
          <Select options={MEMORY_SCOPE_OPTIONS} onChange={(v) => setScope(v)} />
        </Form.Item>
        <Form.Item
          label="作用域标识"
          name="scope_key"
          tooltip="agent_id / user_id / 任务类名 / conversation_id。user 作用域可留空(服务端强制用当前用户),其它作用域必填。"
          rules={[
            {
              required: scopeKeyRequired(scope, "write"),
              message: "该作用域必须指定标识",
            },
          ]}
        >
          <Input
            placeholder={
              scopeKeyRequired(scope, "write")
                ? "例如:3(agent id)"
                : "留空 = 当前用户"
            }
          />
        </Form.Item>
        <Form.Item
          label="标签"
          name="label"
          rules={[{ required: true, message: "请输入标签" }]}
          tooltip="core 层通常是 human / persona / task —— 同标签即同一条记忆。"
        >
          <Input placeholder="例如:persona" />
        </Form.Item>
        <Form.Item
          label="正文"
          name="content"
          rules={[{ required: true, message: "请输入正文" }]}
        >
          <TextArea rows={5} placeholder="记忆的内容 —— 会原样注入每一轮对话的上下文" />
        </Form.Item>
        <Form.Item label="说明" name="description" tooltip="何时该改这个块(只给维护者看,不注入)。">
          <TextArea rows={2} placeholder="可选,例如「用户换门店后要改这条」" />
        </Form.Item>
        <Form.Item label="重要度" name="importance" tooltip="1..10,影响召回打分。">
          <InputNumber min={1} max={10} style={{ width: 120 }} />
        </Form.Item>
      </Form>
    </Modal>
  );
}
