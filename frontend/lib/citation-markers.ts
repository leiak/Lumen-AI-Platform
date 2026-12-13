/**
 * P2-2 引用契约 —— 正文角标与引用清单的对接层。
 *
 * 后端在回答正文里写 `[记忆#550]` / `[知识#3]` / `[网页#2]` 三种标记,
 * 同时在 `msg_metadata.citations` 里给出**同一套**命名空间的引用清单。
 * 本模块负责:
 *
 * 1. 把正文里的标记改写成 markdown 链接,好让 react-markdown 渲染成
 *    可点击的角标。href 用 `#cite-<序号>` 这种相对锚点 —— 既能过
 *    react-markdown 默认的 URL 消毒(只有 http/https/mailto/tel 和相对
 *    路径会原样保留),又不会跟真实页面锚点冲突。
 * 2. 提供标记 ↔ 引用清单的精确匹配(按 `citation_id` 字符串比对)。
 *
 * 纯函数、无副作用,便于单测。
 */
import type { CitationSource } from "@/types/chat";

/**
 * 正文里的引用标记 —— 必须和后端 `lumen_schemas/citations.py` 里的
 * `CITATION_MARKER_RE` 保持一致(三种来源:记忆 / 知识库 / 联网)。
 *
 * 故意**不带** `g` 标志:全局正则带 lastIndex 状态,复用同一个实例
 * 做多次匹配会漏。需要全局匹配的地方用 `new RegExp(src, "g")` 现造。
 */
export const CITATION_MARKER_RE = /\[(记忆|知识|网页)#(\d+)\]/;

/** 改写后链接的 href 前缀。 */
export const CITATION_HREF_PREFIX = "#cite-";

/** 来源类型 → 中文标签(标题缺失时兜底显示)。 */
export const CITATION_KIND_LABELS: Record<string, string> = {
  memory: "记忆",
  knowledge: "知识",
  web: "网页",
};

/**
 * 抽出正文里出现的引用标记(去重、保序)。
 *
 * 确定性解析 —— 不调 LLM(lesson 38:判定与执行分离)。
 */
export function extractCitationMarkers(text: string): string[] {
  if (!text) return [];
  const out: string[] = [];
  const seen = new Set<string>();
  // 用新的正则实例 —— 全局正则带 lastIndex 状态,复用同一个实例会漏匹配。
  const re = new RegExp(CITATION_MARKER_RE.source, "g");
  let m: RegExpExecArray | null;
  while ((m = re.exec(text)) !== null) {
    const marker = `${m[1]}#${m[2]}`;
    if (!seen.has(marker)) {
      seen.add(marker);
      out.push(marker);
    }
  }
  return out;
}

/**
 * 从改写后的 href 里还原引用清单的下标。
 *
 * 不是引用链接(没有 `#cite-` 前缀)时返回 null。
 */
export function parseCitationHref(
  href: string | undefined | null,
): number | null {
  if (!href || !href.startsWith(CITATION_HREF_PREFIX)) return null;
  const raw = href.slice(CITATION_HREF_PREFIX.length);
  if (!/^\d+$/.test(raw)) return null;
  return Number(raw);
}

interface Segment {
  text: string;
  isCode: boolean;
}

/**
 * 按围栏代码块切段 —— 代码块里的内容不参与角标改写。
 *
 * 引号代码块(` ``` `)里的 `[记忆#1]` 只是示例文本,不该变成链接。
 */
function splitCodeBlocks(text: string): Segment[] {
  const segments: Segment[] = [];
  // 未闭合的围栏(流式输出中途)也当成代码段,避免把半截代码里的标记改写掉。
  const re = /```[\s\S]*?(?:```|$)/g;
  let last = 0;
  let m: RegExpExecArray | null;
  while ((m = re.exec(text)) !== null) {
    if (m.index > last) {
      segments.push({ text: text.slice(last, m.index), isCode: false });
    }
    segments.push({ text: m[0], isCode: true });
    last = m.index + m[0].length;
  }
  if (last < text.length) {
    segments.push({ text: text.slice(last), isCode: false });
  }
  return segments;
}

function linkifySegment(text: string, byMarker: Map<string, number>): string {
  const re = new RegExp(CITATION_MARKER_RE.source, "g");
  return text.replace(re, (match, label: string, num: string) => {
    const marker = `${label}#${num}`;
    const idx = byMarker.get(marker);
    // 引用清单里没有这个标记 → 原样保留。
    // 这多半是模型幻觉出来的引用号,做成死链反而误导用户。
    if (idx === undefined) return match;
    return `[${marker}](${CITATION_HREF_PREFIX}${idx})`;
  });
}

/**
 * 把正文里的引用标记改写成指向引用清单的 markdown 链接。
 *
 * 只改写**能在引用清单里对上号**的标记;对不上的(幻觉引用)保持原样。
 * 代码块里的内容不参与改写。
 */
export function injectCitationLinks(
  markdown: string,
  citations?: CitationSource[] | null,
): string {
  if (!markdown || !citations || citations.length === 0) return markdown;

  const byMarker = new Map<string, number>();
  citations.forEach((c, idx) => {
    const id = c?.citation_id;
    if (id && !byMarker.has(id)) byMarker.set(id, idx);
  });
  if (byMarker.size === 0) return markdown;

  return splitCodeBlocks(markdown)
    .map((seg) => (seg.isCode ? seg.text : linkifySegment(seg.text, byMarker)))
    .join("");
}

/**
 * 引用的展示名 —— 优先用引用标记,其次标题,最后按来源类型兜底。
 */
export function citationLabel(
  citation: CitationSource,
  idx: number,
): string {
  if (citation.citation_id) return citation.citation_id;
  if (citation.title) return citation.title;
  if (citation.name) return citation.name;
  const kindLabel =
    citation.kind ? CITATION_KIND_LABELS[citation.kind] : undefined;
  return kindLabel || `来源 ${idx + 1}`;
}
