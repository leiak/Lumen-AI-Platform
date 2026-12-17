"use client";

// frontend/app/dashboard/memory/blocks/page.tsx
// S4(2026-12-17 虚拟上下文方案 · 提案 D)—— 分层记忆块管理页。
//
// 目的:让用户**看见 agent 记住了什么**、**为什么召回它**、并能**纠错**。
// 记忆是黑盒的时候,用户对 agent 的信任只能靠猜;这一页把黑盒拆开。
//
// 页面能力:
//   - 列表(scope / scope_key / 类型 / 是否含失效版本 过滤)
//   - 详情抽屉(正文 + 版本链 + 来源引用)
//   - 标记失效(**不删行**,留档可审计 —— 课程 lesson 08/09)
//   - 新增 core 记忆(replace 语义)
//   - 召回检索(给人看的调试视图,不是给模型的工具)
//
// 深链:`/dashboard/memory/blocks?block_id=N` —— 从聊天里的 `记忆#N` 角标
// 点过来直接打开那条记忆。后端**没有** GET /blocks/{id},所以这里靠
// "列出候选作用域再本地找 id"实现;task_class / session 作用域因为后端
// 强制要求 scope_key、无法枚举,深链找不到时会提示用户手动切换作用域。
//
// 后端零改动 —— 全部复用现有 `/memory/blocks` REST(H2 / H4)。

import { useCallback, useEffect, useMemo, useRef, useState } from "react";
import {
  App,
  Button,
  Card,
  Empty,
  Input,
  Select,
  Space,
  Switch,
  Table,
  Tag,
  Tooltip,
} from "antd";
import type { ColumnsType } from "antd/es/table";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { PlusOutlined, ReloadOutlined, SearchOutlined } from "@ant-design/icons";
import {
  invalidateMemoryBlock,
  listMemoryBlocks,
  searchMemoryBlocks,
  writeMemoryBlock,
} from "@/services/memory_blocks";
import {
  MEMORY_BLOCK_SCOPE_LABEL,
  MEMORY_BLOCK_STATUS_COLOR,
  MEMORY_BLOCK_STATUS_LABEL,
  MEMORY_BLOCK_TYPE_COLOR,
  MEMORY_BLOCK_TYPE_LABEL,
  MEMORY_SCOPE_OPTIONS,
  MEMORY_TYPE_OPTIONS,
  memoryBlockStatus,
  scopeKeyRequired,
} from "@/lib/memory-blocks";
import type {
  MemoryBlock,
  MemoryBlockListParams,
  MemoryBlockScope,
  MemoryBlockSearchResult,
  MemoryBlockType,
  MemoryBlockWritePayload,
} from "@/types/memory_block";
import BlockDetailDrawer from "@/components/memory/BlockDetailDrawer";
import BlockFormModal from "@/components/memory/BlockFormModal";
import BlockInvalidateModal from "@/components/memory/BlockInvalidateModal";
import BlockSearchModal from "@/components/memory/BlockSearchModal";

const SCOPE_OPTIONS = MEMORY_SCOPE_OPTIONS;
const TYPE_OPTIONS = MEMORY_TYPE_OPTIONS;

interface AppliedFilters {
  scope: MemoryBlockScope;
  scopeKey: string;
  blockType?: MemoryBlockType;
  includeInactive: boolean;
}

export default function MemoryBlocksPage() {
  const qc = useQueryClient();
  const { message } = App.useApp();

  // ── 过滤条件:draft(表单上的) + applied(真正发给后端的) ──
  const [scope, setScope] = useState<MemoryBlockScope>("agent");
  const [scopeKey, setScopeKey] = useState("");
  const [blockType, setBlockType] = useState<MemoryBlockType | undefined>(undefined);
  const [includeInactive, setIncludeInactive] = useState(true);
  const [applied, setApplied] = useState<AppliedFilters>({
    scope: "agent",
    scopeKey: "",
    includeInactive: true,
  });

  const listParams: MemoryBlockListParams = useMemo(() => {
    const params: MemoryBlockListParams = {
      scope: applied.scope,
      include_inactive: applied.includeInactive,
      limit: 200,
    };
    // scope=user 时**不要**传 scope_key —— 后端会强制用当前用户,
    // 传别人的 id 会被 403 挡掉。
    if (applied.scope !== "user" && applied.scopeKey) {
      params.scope_key = applied.scopeKey;
    }
    if (applied.blockType) params.block_type = applied.blockType;
    return params;
  }, [applied]);

  const {
    data: blocks = [],
    isLoading,
    error,
    refetch,
  } = useQuery({
    queryKey: ["memory-blocks", listParams],
    queryFn: () => listMemoryBlocks(listParams),
    retry: false,
  });

  // ── 深链: ?block_id=N ──
  const [deepLinkId, setDeepLinkId] = useState<number | null>(null);
  const [deepLinkSource, setDeepLinkSource] = useState<MemoryBlock[] | null>(null);
  /** 深链只提示一次 —— 避免 refetch 时反复弹。 */
  const warnedRef = useRef(false);

  useEffect(() => {
    if (typeof window === "undefined") return;
    const raw = new URLSearchParams(window.location.search).get("block_id");
    if (!raw) return;
    const id = Number(raw);
    if (Number.isFinite(id) && id > 0) setDeepLinkId(id);
  }, []);

  const deepLinkQuery = useQuery({
    queryKey: ["memory-blocks", "deep-link", deepLinkId],
    enabled: deepLinkId != null,
    retry: false,
    queryFn: async () => {
      if (deepLinkId == null) return null;
      // agent / user 两个作用域可以不带 scope_key 列出 → 能枚举。
      // task_class / session 后端强制要 scope_key,枚举不了(已知限制)。
      const candidates = await Promise.allSettled([
        listMemoryBlocks({
          scope: "agent",
          include_inactive: true,
          limit: 1000,
        }),
        listMemoryBlocks({
          scope: "user",
          include_inactive: true,
          limit: 1000,
        }),
      ]);
      for (const c of candidates) {
        if (c.status === "fulfilled") {
          const hit = c.value.find((b) => b.id === deepLinkId);
          if (hit) {
            setDeepLinkSource(c.value);
            return hit;
          }
        }
      }
      setDeepLinkSource(null);
      return null;
    },
  });

  // ── 选中 / 抽屉 ──
  const [selected, setSelected] = useState<MemoryBlock | null>(null);
  const [drawerOpen, setDrawerOpen] = useState(false);

  useEffect(() => {
    if (deepLinkQuery.data) {
      setSelected(deepLinkQuery.data);
      setDrawerOpen(true);
    }
  }, [deepLinkQuery.data]);

  useEffect(() => {
    if (warnedRef.current) return;
    if (!deepLinkQuery.isFetched) return;
    warnedRef.current = true;
    if (deepLinkQuery.data === null && deepLinkId != null) {
      message.warning(
        `未找到记忆块 #${deepLinkId} —— 它可能属于 task_class / session 作用域,请手动切换作用域查询`,
      );
    }
  }, [
    deepLinkQuery.isFetched,
    deepLinkQuery.data,
    deepLinkId,
    message,
  ]);

  const openDetail = useCallback((block: MemoryBlock) => {
    setSelected(block);
    setDrawerOpen(true);
  }, []);

  // ── 失效 ──
  const [invalidateTarget, setInvalidateTarget] = useState<MemoryBlock | null>(null);

  const invalidateMut = useMutation({
    mutationFn: ({ id, reason }: { id: number; reason: string }) =>
      invalidateMemoryBlock(id, reason),
    onSuccess: (block) => {
      message.success(`已标记失效 / Invalidated(记忆块 #${block.id})`);
      setInvalidateTarget(null);
      setDrawerOpen(false);
      qc.invalidateQueries({ queryKey: ["memory-blocks"] });
    },
    onError: (e: Error) =>
      message.error(`标记失效失败 / Failed to invalidate:${e.message}`),
  });

  // ── 新增 core ──
  const [formOpen, setFormOpen] = useState(false);

  const writeMut = useMutation({
    mutationFn: (payload: MemoryBlockWritePayload) => writeMemoryBlock(payload),
    onSuccess: (block) => {
      message.success(`已保存 / Saved(记忆块 #${block.id},v${block.version})`);
      setFormOpen(false);
      qc.invalidateQueries({ queryKey: ["memory-blocks"] });
    },
    onError: (e: Error) => message.error(`保存失败 / Failed to save:${e.message}`),
  });

  // ── 召回检索 ──
  const [searchOpen, setSearchOpen] = useState(false);
  const [searchResult, setSearchResult] = useState<MemoryBlockSearchResult | null>(
    null,
  );

  const searchMut = useMutation({
    mutationFn: (params: {
      scope: MemoryBlockScope;
      scope_key: string;
      query: string;
      top_k: number;
    }) => searchMemoryBlocks(params),
    onSuccess: (res) => setSearchResult(res),
    onError: (e: Error) =>
      message.error(`检索失败 / Search failed:${e.message}`),
  });

  const applyFilters = () => {
    if (scopeKeyRequired(scope, "list") && !scopeKey.trim()) {
      message.warning("该作用域必须填写作用域标识");
      return;
    }
    setApplied({
      scope,
      scopeKey: scopeKey.trim(),
      blockType,
      includeInactive,
    });
  };

  const resetFilters = () => {
    setScope("agent");
    setScopeKey("");
    setBlockType(undefined);
    setIncludeInactive(true);
    setApplied({
      scope: "agent",
      scopeKey: "",
      includeInactive: true,
    });
  };

  const columns: ColumnsType<MemoryBlock> = [
    {
      title: "ID",
      dataIndex: "id",
      key: "id",
      width: 80,
      render: (id: number) => {
        const hit = blocks.find((b) => b.id === id);
        return (
          <Button
            type="link"
            size="small"
            disabled={!hit}
            onClick={() => hit && openDetail(hit)}
          >
            #{id}
          </Button>
        );
      },
    },
    {
      title: "作用域",
      key: "scope",
      width: 160,
      render: (_: unknown, row) => (
        <span>
          {MEMORY_BLOCK_SCOPE_LABEL[row.scope] || row.scope}
          {row.scope_key ? <span style={{ color: "rgba(0,0,0,0.45)" }}> · {row.scope_key}</span> : null}
        </span>
      ),
    },
    {
      title: "类型",
      dataIndex: "block_type",
      key: "block_type",
      width: 130,
      render: (t: string) => (
        <Tag color={MEMORY_BLOCK_TYPE_COLOR[t] || "default"}>
          {MEMORY_BLOCK_TYPE_LABEL[t] || t}
        </Tag>
      ),
    },
    {
      title: "标签",
      dataIndex: "label",
      key: "label",
      width: 120,
    },
    {
      title: "版本",
      dataIndex: "version",
      key: "version",
      width: 70,
      render: (v: number) => `v${v}`,
    },
    {
      title: "重要度",
      dataIndex: "importance",
      key: "importance",
      width: 80,
    },
    {
      title: "来源",
      dataIndex: "source",
      key: "source",
      width: 80,
    },
    {
      title: "状态",
      key: "status",
      width: 110,
      render: (_: unknown, row) => {
        const s = memoryBlockStatus(row);
        return <Tag color={MEMORY_BLOCK_STATUS_COLOR[s]}>{MEMORY_BLOCK_STATUS_LABEL[s]}</Tag>;
      },
    },
    {
      title: "创建时间",
      dataIndex: "created_at",
      key: "created_at",
      width: 180,
      render: (v: string | null) =>
        v ? new Date(v).toLocaleString() : "—",
    },
    {
      title: "操作",
      key: "actions",
      width: 140,
      render: (_: unknown, row) => (
        <Space size="small">
          <Button type="link" size="small" onClick={() => openDetail(row)}>
            详情
          </Button>
          {memoryBlockStatus(row) === "active" ? (
            <Button
              type="link"
              size="small"
              danger
              onClick={() => setInvalidateTarget(row)}
            >
              失效
            </Button>
          ) : null}
        </Space>
      ),
    },
  ];

  const chainBlocks = deepLinkSource?.length ? deepLinkSource : blocks;

  return (
    <div>
      <Card
        title="分层记忆块"
        extra={
          <Space>
            <Tooltip title="召回检索(给人看的调试视图)">
              <Button
                icon={<SearchOutlined />}
                onClick={() => {
                  setSearchResult(null);
                  setSearchOpen(true);
                }}
              >
                召回检索
              </Button>
            </Tooltip>
            <Button
              type="primary"
              icon={<PlusOutlined />}
              onClick={() => setFormOpen(true)}
            >
              新增 core
            </Button>
          </Space>
        }
      >
        <div style={{ marginBottom: 16, color: "rgba(0,0,0,0.45)", fontSize: 13 }}>
          agent 记住了什么、为什么召回它 —— 都能在这里看见并纠错。
          「失效」是标记不是删除,旧版本留档可审计。
        </div>

        <Space wrap style={{ marginBottom: 16 }}>
          <Select
            value={scope}
            onChange={setScope}
            options={SCOPE_OPTIONS}
            style={{ width: 170 }}
            aria-label="作用域"
          />
          <Input
            value={scopeKey}
            onChange={(e) => setScopeKey(e.target.value)}
            onPressEnter={applyFilters}
            placeholder={
              scopeKeyRequired(scope, "list")
                ? "作用域标识(必填)"
                : scope === "user"
                  ? "留空 = 当前用户"
                  : "留空 = 本租户全部"
            }
            style={{ width: 200 }}
            aria-label="作用域标识"
          />
          <Select
            value={blockType}
            onChange={setBlockType}
            options={TYPE_OPTIONS}
            allowClear
            placeholder="全部类型"
            style={{ width: 150 }}
            aria-label="类型"
          />
          <Space size={4}>
            <span>含失效 / 旧版本</span>
            <Switch
              checked={includeInactive}
              onChange={setIncludeInactive}
              aria-label="含失效"
            />
          </Space>
          <Button type="primary" onClick={applyFilters}>
            查询
          </Button>
          <Button onClick={resetFilters}>重置</Button>
          <Tooltip title="刷新">
            <Button icon={<ReloadOutlined />} onClick={() => refetch()} />
          </Tooltip>
        </Space>

        {error ? (
          <div style={{ marginBottom: 12, color: "#cf1322" }}>
            加载失败:{error instanceof Error ? error.message : String(error)}
          </div>
        ) : null}

        <Table
          rowKey="id"
          size="small"
          loading={isLoading}
          columns={columns}
          dataSource={blocks}
          pagination={{ pageSize: 20, showSizeChanger: true }}
          locale={{
            emptyText: (
              <Empty
                image={Empty.PRESENTED_IMAGE_SIMPLE}
                description="该作用域下还没有记忆块"
              />
            ),
          }}
        />
      </Card>

      <BlockDetailDrawer
        open={drawerOpen}
        block={selected}
        blocks={chainBlocks}
        onClose={() => setDrawerOpen(false)}
        onInvalidate={(block) => setInvalidateTarget(block)}
      />

      <BlockInvalidateModal
        open={invalidateTarget != null}
        block={invalidateTarget}
        submitting={invalidateMut.isPending}
        onCancel={() => setInvalidateTarget(null)}
        onConfirm={async (id, reason) => {
          await invalidateMut.mutateAsync({ id, reason });
        }}
      />

      <BlockFormModal
        open={formOpen}
        defaultScope={applied.scope}
        defaultScopeKey={applied.scopeKey}
        submitting={writeMut.isPending}
        onCancel={() => setFormOpen(false)}
        onSubmit={async (payload) => {
          await writeMut.mutateAsync(payload);
        }}
      />

      <BlockSearchModal
        open={searchOpen}
        loading={searchMut.isPending}
        result={searchResult}
        onCancel={() => setSearchOpen(false)}
        onSearch={(params) => {
          searchMut.mutate(params);
        }}
      />
    </div>
  );
}
