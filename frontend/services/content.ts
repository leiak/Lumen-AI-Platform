// frontend/services/content.ts
// M1: ContentItem(内容对象) — 首页/内容列表共用的最小只读接口。

import api from "./auth";

export type ContentStatus =
  | "draft"
  | "generating"
  | "review"
  | "scheduled"
  | "publishing"
  | "published"
  | "failed";

export interface ContentItemListRow {
  id: number;
  title: string;
  topic: string | null;
  content_type: string;
  source: string;
  status: ContentStatus;
  scheduled_at: string | null;
  published_at: string | null;
  updated_at: string | null;
}

export interface ContentListParams {
  status?: ContentStatus;
  content_type?: string;
  q?: string;
  page?: number;
  page_size?: number;
}

export interface ContentListResult {
  items: ContentItemListRow[];
  total: number;
  page: number;
  page_size: number;
}

export async function listContentItems(
  params: ContentListParams = {}
): Promise<ContentListResult> {
  const res = await api.get("/content-items", { params });
  return {
    items: res.data.data as ContentItemListRow[],
    total: res.data.total,
    page: res.data.page,
    page_size: res.data.page_size,
  };
}

export const CONTENT_STATUS_LABEL: Record<ContentStatus, string> = {
  draft: "草稿",
  generating: "生成中",
  review: "待审核",
  scheduled: "待发布",
  publishing: "发布中",
  published: "已发布",
  failed: "失败",
};

export const CONTENT_STATUS_COLOR: Record<ContentStatus, string> = {
  draft: "default",
  generating: "blue",
  review: "orange",
  scheduled: "geekblue",
  publishing: "processing",
  published: "green",
  failed: "red",
};
