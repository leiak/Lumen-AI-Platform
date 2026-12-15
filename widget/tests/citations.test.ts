import { describe, it, expect } from "vitest";
import {
  citationLabel,
  extractCitationMarkers,
  extractCitations,
  injectCitationLinks,
} from "../src/core/citations";
import { mergeDoneMetadata } from "../src/core/sse-merge";

describe("extractCitationMarkers", () => {
  it("抽取正文里的三类标记(去重保序)", () => {
    const text = "见 [记忆#12] 与 [知识#3],还有 [网页#2]。重复 [记忆#12]。";
    expect(extractCitationMarkers(text)).toEqual(["记忆#12", "知识#3", "网页#2"]);
  });

  it("没有标记时返回空数组", () => {
    expect(extractCitationMarkers("普通回答")).toEqual([]);
    expect(extractCitationMarkers("")).toEqual([]);
  });
});

describe("injectCitationLinks", () => {
  const citations = [
    { citation_id: "记忆#12", title: "记忆 · fact", snippet: "片段" },
    { citation_id: "知识#3", title: "KB · 手册" },
  ];

  it("把能在清单里对上号的标记改写成链接", () => {
    const out = injectCitationLinks("依据 [记忆#12] 得出", citations);
    expect(out).toContain("[记忆#12](#cite-0)");
  });

  it("对不上清单的标记保持原样(模型幻觉不做成死链)", () => {
    const out = injectCitationLinks("依据 [记忆#999] 得出", citations);
    expect(out).toBe("依据 [记忆#999] 得出");
  });

  it("代码块里的标记不改写", () => {
    const md = "```\n[记忆#12]\n```\n正文 [记忆#12]";
    const out = injectCitationLinks(md, citations);
    expect(out).toContain("```\n[记忆#12]\n```");
    expect(out).toContain("[记忆#12](#cite-0)");
  });

  it("没有清单时原样返回", () => {
    expect(injectCitationLinks("依据 [记忆#12]", [])).toBe("依据 [记忆#12]");
    expect(injectCitationLinks("依据 [记忆#12]", null)).toBe("依据 [记忆#12]");
  });
});

describe("citationLabel", () => {
  it("优先用 citation_id", () => {
    expect(citationLabel({ citation_id: "记忆#12" }, 0)).toBe("记忆#12");
  });

  it("其次用标题", () => {
    expect(citationLabel({ title: "手册" }, 0)).toBe("手册");
  });

  it("最后按来源类型兜底", () => {
    expect(citationLabel({ kind: "web" }, 2)).toBe("网页");
    expect(citationLabel({}, 2)).toBe("来源 3");
  });
});

describe("extractCitations", () => {
  it("读 metadata.citations", () => {
    const out = extractCitations({
      metadata: { citations: [{ citation_id: "记忆#1", title: "t" }] },
    });
    expect(out).toHaveLength(1);
  });

  it("退回老的 metadata.sources", () => {
    const out = extractCitations({
      metadata: { sources: [{ title: "网页结果" }] },
    });
    expect(out).toHaveLength(1);
    expect(out[0].title).toBe("网页结果");
  });

  it("过滤掉既没标题也没片段的空壳条目", () => {
    const out = extractCitations({
      metadata: { citations: [{ snippet: "" }, { title: "有标题" }] },
    });
    expect(out).toHaveLength(1);
  });

  it("没有 metadata 时返回空数组", () => {
    expect(extractCitations({})).toEqual([]);
  });
});

describe("mergeDoneMetadata — 引用字段", () => {
  it("把 citations / citation_markers 并进 metadata", () => {
    const out = mergeDoneMetadata(
      { content: "x" },
      {
        content: "",
        done: true,
        conversation_id: 1,
        citations: [{ citation_id: "记忆#12" }],
        citation_markers: ["记忆#12"],
      },
    );
    expect(out.metadata?.citations).toHaveLength(1);
    expect(out.metadata?.citation_markers).toEqual(["记忆#12"]);
  });

  it("并进停止原因和技能名", () => {
    const out = mergeDoneMetadata(
      {},
      {
        content: "",
        done: true,
        conversation_id: 1,
        stop_reason: "model_done",
        truncated: false,
        skills: ["代码助手"],
      },
    );
    expect(out.metadata?.stop_reason).toBe("model_done");
    expect(out.metadata?.truncated).toBe(false);
    expect(out.metadata?.skills).toEqual(["代码助手"]);
  });
});
