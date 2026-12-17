// frontend/types/memory_block.ts
// 分层记忆块(后端 `lumen_schemas/memory_blocks.py`)的前端类型。
//
// S4(2026-12-17 虚拟上下文方案 · 提案 D):让用户看见「agent 记住了什么、
// 为什么召回它」,并能纠错。
//
// 字段跟后端 `MemoryBlockRead` **逐字对齐** —— 后端是单一真相源,这里
// 不做"前端友好"的裁剪(裁剪了就没法显示版本链 / 失效原因了)。

/** 记忆作用域 —— 检索必须显式限定,没有"搜全部"的入口。 */
export type MemoryBlockScope = "agent" | "user" | "task_class" | "session";

/** 记忆层 —— core 常驻 / recall 会话派生 / archival 长期事实。 */
export type MemoryBlockType = "core" | "recall" | "archival";

/** 记忆块状态 —— active 生效 / superseded 被新版本取代 / invalidated 被语义失效。 */
export type MemoryBlockStatus = "active" | "superseded" | "invalidated";

export interface MemoryBlock {
  id: number;
  scope: string;
  scope_key: string;
  block_type: string;
  label: string;
  content: string;
  description: string | null;
  limit_chars: number | null;
  /** 版本链 —— core 层同 label 每次改写 version +1。 */
  version: number;
  /** 非空 = 这条是旧版本,已被另一条取代。 */
  superseded_by: number | null;
  /** 非空 = 这条被语义失效(**没有删除**,行还在可审计)。 */
  invalidated_at: string | null;
  invalidated_reason: string | null;
  /** 来源引用 —— 这条记忆是从哪一轮对话沉淀出来的。 */
  session_id: number | null;
  turn_id: number | null;
  /** 写入者身份 —— user / agent / api / import(S2 起由服务端判定)。 */
  source: string;
  content_ref: string | null;
  importance: number;
  created_at: string | null;
}

export interface MemoryBlockListParams {
  scope: MemoryBlockScope;
  /** agent scope 可省略(= 本租户全部 agent);其它 scope 必填。 */
  scope_key?: string;
  block_type?: MemoryBlockType;
  /** 是否含失效 / 被取代的旧版本。默认 true —— 管理页要看版本链。 */
  include_inactive?: boolean;
  limit?: number;
}

export interface MemoryBlockSearchParams {
  scope: MemoryBlockScope;
  /** 检索必须显式限定作用域 —— 后端不提供"搜全部"。 */
  scope_key: string;
  query: string;
  top_k?: number;
}

export interface MemoryBlockSearchHit {
  /** 引用契约里的那个号 —— 答案引用记忆时要带上它。 */
  block_id: number;
  /** 综合分。 */
  score: number;
  /** 相关性分。 */
  relevance: number;
  /** 重要度分。 */
  importance: number;
  /** 新鲜度分。 */
  recency: number;
  block: MemoryBlock;
}

export interface MemoryBlockSearchResult {
  hits: MemoryBlockSearchHit[];
  total: number;
  citation_ids: number[];
}

export interface MemoryBlockWritePayload {
  scope: MemoryBlockScope;
  scope_key?: string | null;
  /**
   * `core` 是 **replace** 语义(同 label 的旧版本被取代,version +1);
   * `recall` / `archival` 是 **append** 语义。
   */
  block_type: MemoryBlockType;
  label: string;
  content: string;
  description?: string | null;
  limit_chars?: number | null;
  importance?: number;
  session_id?: number | null;
  turn_id?: number | null;
  content_ref?: string | null;
}
