/** P2-2 引用契约 —— widget 侧的最小实现。
 *
 *  COPIED from frontend/lib/citation-markers.ts — kept as a verbatim
 *  copy (not a re-export) so the widget has zero dependency on the
 *  Next.js bundle. Update BOTH files when changing the contract.
 *
 *  正文里写的是 `[记忆#550]` / `[知识#3]` / `[网页#2]` 三种标记,后端
 *  同时在 `metadata.citations` 里给出**同一套**命名空间的引用清单。
 *  本模块负责把标记和清单对上,并把标记改写成可点的链接。
 */

/** 一条引用(可溯源的检索片段)。 */
export interface WidgetCitation {
  citation_id?: string;
  kind?: string;
  ref_id?: string | null;
  title?: string;
  snippet?: string;
  score?: number | null;
  url?: string | null;
}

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

/** 抽出正文里出现的引用标记(去重、保序)。 */
export function extractCitationMarkers(text: string): string[] {
  if (!text) return [];
  const out: string[] = [];
  const seen = new Set<string>();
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

interface Segment {
  text: string;
  isCode: boolean;
}

/** 按围栏代码块切段 —— 代码块里的内容不参与角标改写。 */
function splitCodeBlocks(text: string): Segment[] {
  const segments: Segment[] = [];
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
  citations?: WidgetCitation[] | null,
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
export function citationLabel(citation: WidgetCitation, idx: number): string {
  if (citation.citation_id) return citation.citation_id;
  if (citation.title) return citation.title;
  const kindLabel =
    citation.kind ? CITATION_KIND_LABELS[citation.kind] : undefined;
  return kindLabel || `来源 ${idx + 1}`;
}

/**
 * 从消息的 metadata 里读引用清单。
 *
 * 优先用 `metadata.citations`(统一清单:记忆 / 知识库 / 联网);
 * 没有就退回老的 `metadata.sources`(P2-2 之前的消息只有它)。
 */
export function extractCitations(message: {
  metadata?: Record<string, any>;
}): WidgetCitation[] {
  const meta = message.metadata;
  if (!meta) return [];
  const raw = Array.isArray(meta.citations)
    ? meta.citations
    : Array.isArray(meta.sources)
      ? meta.sources
      : [];
  // 过滤掉既没有标题也没有片段的空壳条目 —— 它们点开是空弹窗。
  return raw.filter(
    (c: any) => c && (c.title || c.snippet || c.citation_id),
  ) as WidgetCitation[];
}
