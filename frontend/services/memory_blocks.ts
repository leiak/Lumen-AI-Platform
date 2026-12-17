// frontend/services/memory_blocks.ts
// S4(2026-12-17 虚拟上下文方案 · 提案 D)—— 分层记忆块的 HTTP service。
//
// Style B(独立函数 + `import api from "./auth"`),跟 services/eval_dataset.ts
// 一致。后端零改动 —— 现有 REST 够用:
//   GET  /api/v1/memory/blocks          列表(管理 / 审计)
//   GET  /api/v1/memory/blocks/search   召回检索(scope 必填)
//   POST /api/v1/memory/blocks          写一条(core = replace 语义)
//   POST /api/v1/memory/blocks/{id}/invalidate  失效(不删行,可审计)
//
// 全部走项目标准信封(CLAUDE.md §2):`SingleResponse<T>` → `res.data.data`。

import api from "./auth";
import type {
  MemoryBlock,
  MemoryBlockListParams,
  MemoryBlockSearchParams,
  MemoryBlockSearchResult,
  MemoryBlockWritePayload,
} from "@/types/memory_block";

const BASE = "/memory/blocks";

/** GET /api/v1/memory/blocks —— 列出记忆块。 */
export async function listMemoryBlocks(
  params: MemoryBlockListParams,
): Promise<MemoryBlock[]> {
  const res = await api.get(BASE, { params });
  return (res.data.data ?? []) as MemoryBlock[];
}

/** GET /api/v1/memory/blocks/search —— 召回检索(带引用契约的 block id)。 */
export async function searchMemoryBlocks(
  params: MemoryBlockSearchParams,
): Promise<MemoryBlockSearchResult> {
  const res = await api.get(`${BASE}/search`, { params });
  const data = res.data.data ?? {};
  return {
    hits: (data.hits ?? []) as MemoryBlockSearchResult["hits"],
    total: data.total ?? 0,
    citation_ids: (data.citation_ids ?? []) as number[],
  };
}

/** POST /api/v1/memory/blocks —— 写一条记忆。 */
export async function writeMemoryBlock(
  payload: MemoryBlockWritePayload,
): Promise<MemoryBlock> {
  const res = await api.post(BASE, payload);
  return res.data.data as MemoryBlock;
}

/**
 * POST /api/v1/memory/blocks/{id}/invalidate —— 标记失效(**不删行**)。
 *
 * 课程 lesson 08 / 09:矛盾时 invalidate 而非 delete —— 旧版本留档可审计。
 */
export async function invalidateMemoryBlock(
  blockId: number,
  reason: string,
): Promise<MemoryBlock> {
  const res = await api.post(`${BASE}/${blockId}/invalidate`, { reason });
  return res.data.data as MemoryBlock;
}
