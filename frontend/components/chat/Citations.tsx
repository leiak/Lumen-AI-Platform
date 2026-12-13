"use client";

import { useState } from "react";
import { Tooltip, Modal, Empty, Tag } from "antd";
import { FileTextOutlined, LinkOutlined } from "@ant-design/icons";
import { CITATION_KIND_LABELS } from "@/lib/citation-markers";
import type { CitationSource } from "@/types/chat";

interface CitationsProps {
  sources: CitationSource[];
  /**
   * P2-2:外部接管预览。
   *
   * 传了就调它(不再开组件内部的弹窗)—— MessageBubble 用同一个弹窗
   * 同时服务"正文角标"和"下方角标列表",避免两个弹窗两套逻辑。
   */
  onPreview?: (citation: CitationSource) => void;
}

/**
 * 引用溯源弹窗 —— 看被引用的那一段原文。
 *
 * 独立成组件是因为两个地方要用:正文里的角标(MessageBubble)和下方的
 * 角标列表(Citations)。
 */
export function CitationPreviewModal({
  citation,
  onClose,
}: {
  citation: CitationSource | null;
  onClose: () => void;
}) {
  return (
    <Modal
      open={!!citation}
      title={
        citation ? (
          <span>
            <FileTextOutlined style={{ marginRight: 8 }} />
            {citation.title || citation.name || citation.citation_id || "来源详情"}
          </span>
        ) : null
      }
      footer={null}
      onCancel={onClose}
      width={640}
    >
      {citation ? (
        <div>
          <div style={{ marginBottom: 12 }}>
            {citation.citation_id && (
              <Tag color="blue">{citation.citation_id}</Tag>
            )}
            {citation.ref_id && (
              <Tag>ref: {citation.ref_id}</Tag>
            )}
            {citation.document_id != null && (
              <Tag color="blue">document_id: {citation.document_id}</Tag>
            )}
            {citation.score != null && (
              <Tag color="green">相似度: {Number(citation.score).toFixed(3)}</Tag>
            )}
            {citation.url && (
              <a href={citation.url} target="_blank" rel="noopener noreferrer">
                <LinkOutlined /> 打开原链接
              </a>
            )}
          </div>
          {citation.snippet || citation.content ? (
            <div className="chat-citations__snippet">
              {citation.snippet || citation.content}
            </div>
          ) : (
            <Empty description="该来源没有可预览的片段" />
          )}
        </div>
      ) : null}
    </Modal>
  );
}

/**
 * Numbered citation chips rendered below an assistant message.
 *
 * Click behavior (graceful fallback when source-open flow is incomplete):
 *  1. If `source.url` is set, open in a new tab.
 *  2. Otherwise, if `source.document_id` is set, navigate to the
 *     knowledge base document page.
 *  3. Otherwise, open a modal showing the source snippet / metadata.
 *
 * This keeps the chip clickable and useful even before the backend
 * implements the deep-link flow.
 *
 * P2-2:角标上的编号优先用 `citation_id`(正文里那个 `记忆#550` 标记),
 * 这样正文角标和这里的角标是同一个号,用户能对上。
 */
export function Citations({ sources, onPreview }: CitationsProps) {
  const [preview, setPreview] = useState<CitationSource | null>(null);

  if (!sources || sources.length === 0) {
    return null;
  }

  const handleClick = (src: CitationSource, idx: number) => {
    // 外部接管(正文角标和列表共用一个弹窗)。
    if (onPreview) {
      onPreview(src);
      return;
    }
    if (src.url) {
      window.open(src.url, "_blank", "noopener,noreferrer");
    } else if (src.document_id) {
      // Best-effort navigation; if the page doesn't exist yet, the user
      // still gets the snippet modal below.
      const target = `/dashboard/knowledge?document=${src.document_id}`;
      try {
        window.open(target, "_blank");
      } catch (e) {
        // ignore
      }
    }
    // Always show the snippet modal so the chip is never a dead button.
    setPreview(sources[idx] || src);
  };

  return (
    <div className="chat-citations">
      <div className="chat-citations__label">参考来源</div>
      <div className="chat-citations__chips">
        {sources.map((src, idx) => {
          const title =
            src.title ||
            src.name ||
            (src.kind ? CITATION_KIND_LABELS[src.kind] : undefined) ||
            `来源 ${idx + 1}`;
          const tooltipText = src.snippet || src.content || title;
          // P2-2:有 citation_id 就用它当角标编号,和正文里的标记一致。
          const badge = src.citation_id || String(idx + 1);
          return (
            <Tooltip key={src.citation_id ?? src.id ?? idx} title={tooltipText} placement="top">
              <button
                type="button"
                className="chat-citation-chip"
                onClick={() => handleClick(src, idx)}
                aria-label={`查看来源 ${badge}: ${title}`}
              >
                <span className="chat-citation-chip__index">{badge}</span>
                <FileTextOutlined style={{ marginRight: 4 }} />
                <span className="chat-citation-chip__title">{title}</span>
              </button>
            </Tooltip>
          );
        })}
      </div>

      {!onPreview && (
        <CitationPreviewModal
          citation={preview}
          onClose={() => setPreview(null)}
        />
      )}
    </div>
  );
}
