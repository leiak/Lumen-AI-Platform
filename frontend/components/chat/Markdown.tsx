"use client";

import ReactMarkdown from "react-markdown";
import remarkGfm from "remark-gfm";
import rehypeHighlight from "rehype-highlight";
import { CodeBlock, InlineCode } from "./CodeBlock";
import type { Components } from "react-markdown";
import {
  injectCitationLinks,
  parseCitationHref,
} from "@/lib/citation-markers";
import type { CitationSource } from "@/types/chat";

interface MarkdownProps {
  content: string;
  /**
   * P2-2:统一引用清单 —— 正文里的 `[记忆#550]` 这类标记会按
   * `citation_id` 精确对上清单条目,渲染成可点击的角标。
   */
  citations?: CitationSource[];
  /** P2-2:点正文角标时的回调(打开溯源弹窗)。 */
  onCitationClick?: (citation: CitationSource) => void;
}

/**
 * Render assistant content as Markdown.
 * - GitHub-flavored Markdown via remark-gfm (tables, task lists, strikethrough, autolinks)
 * - Syntax highlighting via rehype-highlight
 * - Custom code-block renderer with language label and copy-to-clipboard
 *
 * Streaming: react-markdown re-parses on every render; partial Markdown
 * (e.g. an unclosed code fence) is handled gracefully — the parser simply
 * leaves the incomplete block as inline text until the next chunk arrives.
 *
 * P2-2:正文里的引用标记(`[记忆#550]` / `[知识#3]` / `[网页#2]`)会先被
 * 改写成指向引用清单的链接,再由 `a` 组件渲染成角标按钮 —— 点开就能
 * 看到当初被引用的那段原文。对不上清单的标记(模型幻觉)保持普通文本。
 */
export function Markdown({ content, citations, onCitationClick }: MarkdownProps) {
  const components: Components = {
    code({ inline, className, children, ...rest }: any) {
      if (inline) {
        return <InlineCode>{children}</InlineCode>;
      }
      // Block code (with or without a language tag)
      return <CodeBlock className={className}>{children}</CodeBlock>;
    },
    a({ children, href, node, ...rest }: any) {
      const safeHref = typeof href === "string" ? href : "#";
      // P2-2:引用角标 —— href 形如 `#cite-<清单下标>`。
      const citeIdx = parseCitationHref(safeHref);
      if (citeIdx !== null && citations && citations[citeIdx]) {
        const citation = citations[citeIdx];
        return (
          <button
            type="button"
            className="chat-md-citation"
            data-citation-id={citation.citation_id}
            title={citation.snippet || citation.title || citation.citation_id}
            onClick={() => onCitationClick?.(citation)}
          >
            {children}
          </button>
        );
      }
      const isExternal = /^https?:\/\//i.test(safeHref);
      return (
        <a
          href={safeHref}
          target={isExternal ? "_blank" : undefined}
          rel={isExternal ? "noopener noreferrer" : undefined}
          className="chat-md-link"
          {...rest}
        >
          {children}
        </a>
      );
    },
    table({ children, ...rest }: any) {
      return (
        <div className="chat-md-table-wrap">
          <table className="chat-md-table" {...rest}>
            {children}
          </table>
        </div>
      );
    },
  };

  return (
    <div className="chat-md">
      <ReactMarkdown
        remarkPlugins={[remarkGfm]}
        rehypePlugins={[rehypeHighlight]}
        components={components}
      >
        {injectCitationLinks(content || "", citations)}
      </ReactMarkdown>
    </div>
  );
}
