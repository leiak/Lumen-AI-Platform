// frontend/lib/memory-blocks.ts
// S4(2026-12-17 虚拟上下文方案 · 提案 D)—— 记忆块的展示层派生逻辑。
//
// 后端 `MemoryBlockRead` 给的是"事实字段"(superseded_by / invalidated_at),
// 前端要回答的是"这条现在算什么状态" —— 这个判断在这里做一次,
// 列表页 / 详情抽屉 / 搜索结果共用,避免三处各写一套。

import type {
  MemoryBlock,
  MemoryBlockScope,
  MemoryBlockStatus,
  MemoryBlockType,
} from "@/types/memory_block";

export const MEMORY_BLOCK_STATUS_LABEL: Record<MemoryBlockStatus, string> = {
  active: "生效中",
  superseded: "已被取代",
  invalidated: "已失效",
};

export const MEMORY_BLOCK_STATUS_COLOR: Record<MemoryBlockStatus, string> = {
  active: "green",
  superseded: "default",
  invalidated: "red",
};

export const MEMORY_BLOCK_TYPE_LABEL: Record<string, string> = {
  core: "常驻 (core)",
  recall: "会话 (recall)",
  archival: "长期 (archival)",
};

export const MEMORY_BLOCK_TYPE_COLOR: Record<string, string> = {
  core: "purple",
  recall: "cyan",
  archival: "blue",
};

export const MEMORY_BLOCK_SCOPE_LABEL: Record<string, string> = {
  agent: "智能体",
  user: "用户",
  task_class: "任务类",
  session: "会话",
};

/** 作用域下拉选项 —— 列表页过滤 + 表单共用一份,免得两处漂移。 */
export const MEMORY_SCOPE_OPTIONS: { value: MemoryBlockScope; label: string }[] = [
  { value: "agent", label: "agent(智能体)" },
  { value: "user", label: "user(当前用户)" },
  { value: "task_class", label: "task_class(任务类)" },
  { value: "session", label: "session(会话)" },
];

/** 类型下拉选项。 */
export const MEMORY_TYPE_OPTIONS: { value: MemoryBlockType; label: string }[] = (
  Object.keys(MEMORY_BLOCK_TYPE_LABEL) as MemoryBlockType[]
).map((t) => ({ value: t, label: MEMORY_BLOCK_TYPE_LABEL[t] }));

/**
 * 这条记忆当前算是什么状态。
 *
 * 判定顺序有讲究:**先失效、后取代** —— 被显式 invalidate 的块即使
 * 同时也是旧版本,也要显示"已失效"(失效是人为纠错,优先于版本链)。
 */
export function memoryBlockStatus(block: MemoryBlock): MemoryBlockStatus {
  if (block.invalidated_at) return "invalidated";
  if (block.superseded_by) return "superseded";
  return "active";
}

/**
 * 这个作用域下 `scope_key` 是不是必填。
 *
 * 依据后端 `resolve_scope` 的三条分支:
 * - `agent`  → 列表时可空(= 本租户全部 agent),但**搜索 / 写入**必须给
 * - `user`   → 服务端强制用当前用户,前端不用给
 * - `task_class` / `session` → 必填
 */
export function scopeKeyRequired(
  scope: MemoryBlockScope,
  mode: "list" | "search" | "write" = "list",
): boolean {
  if (scope === "user") return false;
  if (scope === "agent") return mode !== "list";
  return true;
}

/**
 * 当前登录用户 id —— 从 localStorage 的 `user` 里读。
 *
 * 只用于 `scope=user` 的检索(后端 `resolve_scope` 要求 scope_key 等于
 * 当前用户 id,否则 403)。读不到就返回 null,让调用方自己报错而不是
 * 悄悄发一个错的 scope_key。
 */
export function getCurrentUserId(): number | null {
  if (typeof window === "undefined") return null;
  try {
    const raw = window.localStorage.getItem("user");
    if (!raw) return null;
    const parsed = JSON.parse(raw);
    return typeof parsed?.id === "number" ? parsed.id : null;
  } catch {
    // 解析失败不阻塞 UI —— 调用方拿到 null 会给出明确提示。
    return null;
  }
}

/** 版本链 —— 同一 (scope, scope_key, label, block_type) 的所有版本,新→旧。 */
export function versionChain(
  blocks: MemoryBlock[],
  target: MemoryBlock,
): MemoryBlock[] {
  return blocks
    .filter(
      (b) =>
        b.scope === target.scope &&
        b.scope_key === target.scope_key &&
        b.label === target.label &&
        b.block_type === target.block_type,
    )
    .sort((a, b) => b.version - a.version);
}
