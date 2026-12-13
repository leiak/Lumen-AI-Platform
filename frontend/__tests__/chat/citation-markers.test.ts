/**
 * P2-2 引用契约 —— 正文角标 ↔ 引用清单的对接层单测。
 *
 * 后端在正文里写 `[记忆#550]` / `[知识#3]` / `[网页#2]`,同时给出
 * `citation_id` 一致的引用清单。前端要把标记改成可点击的角标,
 * 而且**对不上清单的标记不能变成链接**(那是模型幻觉出来的)。
 */
import { describe, it, expect } from "vitest";
import {
  CITATION_MARKER_RE,
  extractCitationMarkers,
  injectCitationLinks,
  parseCitationHref,
} from "@/lib/citation-markers";
import type { CitationSource } from "@/types/chat";

const citations: CitationSource[] = [
  {
    citation_id: "记忆#550",
    kind: "memory",
    ref_id: "550",
    title: "记忆 · fact",
    snippet: "本店本月销售额 120 万",
  },
  {
    citation_id: "知识#1",
    kind: "knowledge",
    ref_id: "chunk-1",
    title: "KB · a.pdf",
    snippet: "销售额 120 万",
  },
  {
    citation_id: "网页#2",
    kind: "web",
    title: "某新闻",
    snippet: "摘要",
    url: "https://example.com",
  },
];

describe("extractCitationMarkers", () => {
  it("找出三种来源的标记", () => {
    const markers = extractCitationMarkers(
      "本月销售额 120 万[记忆#550],详见 [知识#1] 与 [网页#2]。",
    );
    expect(markers).toEqual(["记忆#550", "知识#1", "网页#2"]);
  });

  it("去重且保序", () => {
    const markers = extractCitationMarkers(
      "[知识#1] 先看这个,然后 [记忆#7],再回到 [知识#1]",
    );
    expect(markers).toEqual(["知识#1", "记忆#7"]);
  });

  it("空正文返回空数组", () => {
    expect(extractCitationMarkers("")).toEqual([]);
    expect(extractCitationMarkers("没有引用")).toEqual([]);
  });

  it("不认识的方括号内容不当成引用", () => {
    expect(extractCitationMarkers("[引用#1] [Source: KB] [1] [todo]")).toEqual(
      [],
    );
  });

  it("编号不是数字的不认", () => {
    expect(extractCitationMarkers("[记忆#] [记忆#abc]")).toEqual([]);
  });
});

describe("injectCitationLinks", () => {
  it("把清单里有的标记改写成链接", () => {
    const out = injectCitationLinks("销售额 120 万[记忆#550]", citations);
    expect(out).toBe("销售额 120 万[记忆#550](#cite-0)");
  });

  it("按清单下标编号 —— 正文标记和清单能对上", () => {
    const out = injectCitationLinks("[知识#1] 和 [网页#2]", citations);
    expect(out).toBe("[知识#1](#cite-1) 和 [网页#2](#cite-2)");
  });

  it("清单里没有的标记保持原样(幻觉引用不做成死链)", () => {
    const out = injectCitationLinks("我瞎编的 [记忆#999]", citations);
    expect(out).toBe("我瞎编的 [记忆#999]");
  });

  it("代码块里的标记不改写", () => {
    const md = "示例:\n```\n[记忆#550]\n```\n正文 [记忆#550]";
    const out = injectCitationLinks(md, citations);
    expect(out).toContain("```\n[记忆#550]\n```");
    expect(out).toContain("正文 [记忆#550](#cite-0)");
  });

  it("没有引用清单时原样返回", () => {
    expect(injectCitationLinks("正文 [记忆#550]", [])).toBe("正文 [记忆#550]");
    expect(injectCitationLinks("正文 [记忆#550]", undefined)).toBe(
      "正文 [记忆#550]",
    );
  });

  it("清单里没有 citation_id 时不改写", () => {
    const out = injectCitationLinks("正文 [记忆#550]", [{ title: "x" }]);
    expect(out).toBe("正文 [记忆#550]");
  });
});

describe("parseCitationHref", () => {
  it("还原引用清单下标", () => {
    expect(parseCitationHref("#cite-3")).toBe(3);
    expect(parseCitationHref("#cite-0")).toBe(0);
  });

  it("不是引用链接返回 null", () => {
    expect(parseCitationHref("https://example.com")).toBeNull();
    expect(parseCitationHref("#anchor")).toBeNull();
    expect(parseCitationHref("#cite-abc")).toBeNull();
    expect(parseCitationHref(undefined)).toBeNull();
  });

  it("注入 → 解析 能往返", () => {
    const out = injectCitationLinks("[网页#2]", citations);
    const m = out.match(/\(#(cite-\d+)\)/);
    expect(m).not.toBeNull();
    expect(parseCitationHref(`#${m![1]}`)).toBe(2);
  });
});

describe("CITATION_MARKER_RE", () => {
  it("和后端保持一致的三种来源", () => {
    // 每次都用新的正则实例 —— 全局正则带 lastIndex 状态,复用会漏匹配。
    const first = (s: string) =>
      new RegExp(CITATION_MARKER_RE.source, "g").exec(s)?.[1];
    expect(first("[记忆#1]")).toBe("记忆");
    expect(first("[知识#1]")).toBe("知识");
    expect(first("[网页#1]")).toBe("网页");
  });
});
