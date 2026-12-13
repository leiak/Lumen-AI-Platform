/**
 * Tests for the pure helper that merges the final SSE `done` event's
 * metadata into the streaming assistant message in local state.
 *
 * Why a pure helper: the page.tsx streaming code is a complex async
 * generator over SSE — hard to test in jsdom. The metadata merge is
 * the part that actually has business logic ("don't clobber existing
 * metadata fields, only patch the keys that arrived"), so we extract
 * it and test it directly.
 */
import { describe, it, expect } from "vitest";
import { mergeDoneMetadata, extractCitations } from "@/lib/chat-sse-utils";
import type { Message } from "@/types/chat";

const baseMsg: Message = {
  id: 0,
  conversation_id: 1,
  role: "assistant",
  content: "answer",
  created_at: "2026-06-04T00:00:00Z",
};

describe("mergeDoneMetadata", () => {
  it("returns the same message when done event has no metadata fields", () => {
    const out = mergeDoneMetadata(baseMsg, { content: "", done: true, conversation_id: 1 });
    expect(out).toBe(baseMsg);
  });

  it("attaches search_status when present", () => {
    const out = mergeDoneMetadata(baseMsg, {
      content: "", done: true, conversation_id: 1, search_status: "empty",
    });
    expect(out.metadata).toEqual({ search_status: "empty" });
  });

  it("attaches sources when present", () => {
    const sources = [{ title: "T", url: "u", snippet: "s" }];
    const out = mergeDoneMetadata(baseMsg, {
      content: "", done: true, conversation_id: 1, sources,
    });
    expect(out.metadata?.sources).toEqual(sources);
  });

  it("preserves existing metadata fields (e.g. attachments) when patching", () => {
    const msg: Message = {
      ...baseMsg,
      metadata: { attachments: [{ name: "a.txt", size: 1, mime_type: "text/plain" }] },
    };
    const out = mergeDoneMetadata(msg, {
      content: "", done: true, conversation_id: 1, search_status: "ok",
    });
    expect(out.metadata).toEqual({
      attachments: [{ name: "a.txt", size: 1, mime_type: "text/plain" }],
      search_status: "ok",
    });
  });

  it("returns a new object (does not mutate the input message)", () => {
    const out = mergeDoneMetadata(baseMsg, {
      content: "", done: true, conversation_id: 1, search_status: "ok",
    });
    expect(out).not.toBe(baseMsg);
    expect(baseMsg.metadata).toBeUndefined(); // unchanged
  });

  // P2-2:统一引用清单 + 正文里解析出的引用标记。
  it("attaches citations and citation_markers when present", () => {
    const citations = [
      {
        citation_id: "记忆#550",
        kind: "memory",
        title: "记忆 · fact",
        snippet: "本店本月销售额 120 万",
      },
    ];
    const out = mergeDoneMetadata(baseMsg, {
      content: "", done: true, conversation_id: 1,
      citations,
      citation_markers: ["记忆#550"],
    });
    expect(out.metadata?.citations).toEqual(citations);
    expect(out.metadata?.citation_markers).toEqual(["记忆#550"]);
  });

  it("does not clobber citations with an absent citations field", () => {
    const msg: Message = {
      ...baseMsg,
      metadata: { citations: [{ citation_id: "知识#1" }] },
    };
    const out = mergeDoneMetadata(msg, {
      content: "", done: true, conversation_id: 1, search_status: "ok",
    });
    expect(out.metadata?.citations).toEqual([{ citation_id: "知识#1" }]);
  });
});

describe("extractCitations", () => {
  it("优先读统一的 citations 清单", () => {
    const msg: Message = {
      ...baseMsg,
      metadata: {
        citations: [{ citation_id: "记忆#550", title: "记忆 · fact" }],
        sources: [{ title: "旧来源" }],
      },
    };
    const out = extractCitations(msg);
    expect(out).toHaveLength(1);
    expect(out[0].citation_id).toBe("记忆#550");
  });

  it("没有 citations 时退回老的 sources", () => {
    const msg: Message = {
      ...baseMsg,
      metadata: { sources: [{ title: "旧来源", url: "https://a" }] },
    };
    const out = extractCitations(msg);
    expect(out).toHaveLength(1);
    expect(out[0].title).toBe("旧来源");
  });

  it("空壳条目被过滤掉", () => {
    const msg: Message = {
      ...baseMsg,
      metadata: { citations: [{ foo: "bar" }, { title: "有标题" }] },
    };
    const out = extractCitations(msg);
    expect(out).toHaveLength(1);
    expect(out[0].title).toBe("有标题");
  });

  it("没有 metadata 时返回空数组", () => {
    expect(extractCitations(baseMsg)).toEqual([]);
  });
});
