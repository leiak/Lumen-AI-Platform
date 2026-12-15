/** SSE done-event metadata merger.
 *  COPIED from frontend/lib/chat-sse-utils.ts — kept as a verbatim
 *  copy (not a re-export) so the widget has zero dependency on the
 *  Next.js bundle. Update BOTH files when adding fields to the
 *  done event.
 *
 *  Type adjustments vs source: the source imports `Message` from
 *  `@/types/chat`. The widget has its own ChatMessage type (defined
 *  in LumenChat.ts), so we use a local minimal interface here to keep
 *  this module import-free.
 */

export interface WidgetDoneEvent {
  content: string;
  done: boolean;
  conversation_id: number;
  search_status?: "ok" | "empty" | "error" | "disabled";
  sources?: Array<{ title?: string; url?: string; snippet?: string }>;
  /** 技能名列表(M16 —— 这次回答用到了哪些已装技能)。 */
  skills?: string[];
  /**
   * P0-4:agent 循环为什么停。
   *
   * `model_done` = 模型自己答完了;`budget_exhausted` = 工具轮次预算用完;
   * `no_progress` = 模型在原地重复同样的调用。
   */
  stop_reason?: string;
  /** 回合被掐断(预算 / 空转)时为 true。 */
  truncated?: boolean;
  /**
   * P2-2:统一引用清单 —— 记忆 / 知识库 / 联网搜索合并成一份。
   *
   * 每条带 `citation_id`(正文里出现的那个标记,如 `记忆#550`),
   * 前端按它把正文角标和引用清单对上,点开角标就能溯源。
   */
  citations?: Array<{
    citation_id?: string;
    kind?: string;
    ref_id?: string | null;
    title?: string;
    snippet?: string;
    score?: number | null;
    url?: string | null;
  }>;
  /** P2-2:从正文里解析出的引用标记(去重保序)。 */
  citation_markers?: string[];
}

export interface WidgetMessage {
  content?: string;
  role?: string;
  metadata?: Record<string, any>;
  [key: string]: any;
}

/** Merge the metadata fields from the final SSE `done` event into the
 *  streaming assistant message. Returns the same reference when the
 *  event has nothing to patch. */
export function mergeDoneMetadata(message: WidgetMessage, ev: WidgetDoneEvent): WidgetMessage {
  const hasSearchStatus = ev.search_status !== undefined;
  const hasSources = ev.sources !== undefined;
  const hasSkills = ev.skills !== undefined;
  const hasStopReason = ev.stop_reason !== undefined;
  const hasCitations = ev.citations !== undefined;
  const hasCitationMarkers = ev.citation_markers !== undefined;
  if (
    !hasSearchStatus &&
    !hasSources &&
    !hasSkills &&
    !hasStopReason &&
    !hasCitations &&
    !hasCitationMarkers
  ) {
    return message;
  }
  return {
    ...message,
    metadata: {
      ...(message.metadata || {}),
      ...(hasSearchStatus ? { search_status: ev.search_status } : {}),
      ...(hasSources ? { sources: ev.sources } : {}),
      ...(hasSkills ? { skills: ev.skills } : {}),
      ...(hasStopReason
        ? { stop_reason: ev.stop_reason, truncated: ev.truncated === true }
        : {}),
      // P2-2:统一引用清单 + 正文里的引用标记。
      ...(hasCitations ? { citations: ev.citations } : {}),
      ...(hasCitationMarkers ? { citation_markers: ev.citation_markers } : {}),
    },
  };
}
