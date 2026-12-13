export interface Message {
  id: number;
  conversation_id: number;
  role: 'user' | 'assistant' | 'system';
  content: string;
  metadata?: Record<string, any>;
  created_at: string;
}

/**
 * One agent step shown in the "执行过程" panel.
 *
 * The backend streams these over SSE (P0-3):
 *   - `tool_call`  → a tool is about to run  (status: "running")
 *   - `tool_result`→ the tool finished        (status: "ok" | "error")
 *   - `step`       → one LLM round finished   (status: "ok" | "error")
 *
 * They are collected on the assistant message under
 * `metadata.agent_steps`.
 */
export interface AgentStep {
  /** Round index for LLM steps, tool index for tool steps. */
  index?: number;
  kind: "llm" | "tool";
  /** Tool name, or model name for LLM steps. */
  name?: string;
  /** Provider-side tool call id — used to pair call with result. */
  call_id?: string;
  status: "running" | "ok" | "error";
  duration_ms?: number;
  error?: string;
  /** Truncated preview of the tool arguments. */
  args_preview?: string;
  /** Truncated preview of the tool result. */
  result_preview?: string;
  /** Token usage for LLM steps. */
  input_tokens?: number;
  output_tokens?: number;
  total_tokens?: number;
  /** How many tool calls the model asked for in this round. */
  tool_call_count?: number;
  /**
   * P1-3:工具结果的接地校验结论(CRITIC)。
   *
   * `verdict` = "pass" 放行 / "fail" 未通过(模型会被要求重试) /
   * "skip" 校验器不可用(放行) / "cap_reached" 轮数用满(放行)。
   */
  verification?: {
    verdict?: string;
    attempt?: number;
    max_rounds?: number;
    violations?: string[];
  } | null;
}

export interface Conversation {
  id: number;
  title: string;
  agent_id?: number;
  agent_name?: string;
  created_at: string;
  updated_at: string;
}

/**
 * A single citation / source attached to an assistant message.
 * The backend (or any RAG layer) can attach a `sources` array to
 * `Message.metadata`; the chat UI renders it as numbered chips.
 *
 * All fields are optional so we degrade gracefully when the backend
 * returns only a subset.
 */
export interface CitationSource {
  /** Stable identifier for the source (chunk id, document id, URL, etc.) */
  id?: string | number;
  /** Human-readable title, e.g. document filename. */
  title?: string;
  /** Alias for `title` — some backends use `name`. */
  name?: string;
  /** Optional URL to open the source in a new tab. */
  url?: string;
  /** Document id (from the knowledge base) for navigation. */
  document_id?: number;
  /** Knowledge base id the document belongs to. */
  knowledge_base_id?: number;
  /** Short snippet shown in the preview modal. */
  snippet?: string;
  /** Full content (used as a fallback for the snippet). */
  content?: string;
  /** Relevance score from retrieval (0-1). */
  score?: number;
  /**
   * P2-2:统一引用标记 —— 正文里出现的那个角标(如 `记忆#550`)。
   *
   * 后端三种来源(记忆 / 知识库 / 联网)共用这一套命名空间,前端按它
   * 把正文里的角标和引用清单精确对上。
   */
  citation_id?: string;
  /** P2-2:来源类型 —— `memory` / `knowledge` / `web`。 */
  kind?: string;
  /** P2-2:原始来源 id(memory block id / chunk id / URL)。 */
  ref_id?: string;
  /** Free-form extra metadata. */
  [key: string]: any;
}

/**
 * Reference to an attachment the user uploaded alongside a chat message.
 * The content_text is sent inline to /chat/stream (V1 simplification).
 */
export interface AttachmentRef {
  file_id: string;
  name: string;
  size: number;
  mime_type: string;
  content_text: string;
}
