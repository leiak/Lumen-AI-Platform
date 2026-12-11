"use client";

// 内容资产 · 字幕 — 轻量列表页。
// 只做"看 + 下载 + 删除", 复用既有 subtitles API; 生成入口在内容详情/
// 视频合成里, 这里不重复做创作表单(旧 /dashboard/tts 仍保留完整创作页)。

import { useCallback, useEffect, useState } from "react";
import {
  App,
  Button,
  Card,
  Empty,
  Space,
  Table,
  Tag,
  Tooltip,
} from "antd";
import {
  DeleteOutlined,
  DownloadOutlined,
  FileTextOutlined,
  ReloadOutlined,
} from "@ant-design/icons";
import type { ColumnsType } from "antd/es/table";
import {
  deleteSubtitle,
  downloadSubtitleUrl,
  listSubtitles,
} from "@/services/subtitle";
import type { SubtitleListItem } from "@/types/subtitle";

function getToken(): string | null {
  if (typeof window === "undefined") return null;
  return window.localStorage.getItem("access_token");
}

export default function SubtitlesPage() {
  const { message, modal } = App.useApp();
  const [rows, setRows] = useState<SubtitleListItem[]>([]);
  const [total, setTotal] = useState(0);
  const [page, setPage] = useState(1);
  const [pageSize, setPageSize] = useState(20);
  const [loading, setLoading] = useState(false);

  const reload = useCallback(async () => {
    setLoading(true);
    try {
      const res = await listSubtitles({ page, page_size: pageSize });
      setRows(res.items);
      setTotal(res.total);
    } catch (e) {
      message.error(`加载字幕列表失败: ${(e as Error).message}`);
    } finally {
      setLoading(false);
    }
  }, [message, page, pageSize]);

  useEffect(() => {
    void reload();
  }, [reload]);

  const onDownload = async (id: number) => {
    const token = getToken();
    if (!token) {
      message.error("未登录");
      return;
    }
    try {
      const res = await fetch(downloadSubtitleUrl(id), {
        headers: { Authorization: `Bearer ${token}` },
      });
      if (!res.ok) throw new Error(`HTTP ${res.status}`);
      const blob = await res.blob();
      const url = URL.createObjectURL(blob);
      const a = document.createElement("a");
      a.href = url;
      a.download = `subtitle_${id}.srt`;
      a.click();
      setTimeout(() => URL.revokeObjectURL(url), 1000);
    } catch (e) {
      message.error(`下载失败: ${(e as Error).message}`);
    }
  };

  const onDelete = (id: number) => {
    modal.confirm({
      title: "确认删除该字幕?",
      onOk: async () => {
        try {
          await deleteSubtitle(id);
          message.success("已删除");
          void reload();
        } catch (e) {
          message.error(`删除失败: ${(e as Error).message}`);
        }
      },
    });
  };

  const columns: ColumnsType<SubtitleListItem> = [
    { title: "ID", dataIndex: "id", width: 70 },
    {
      title: "语言",
      dataIndex: "language",
      width: 90,
      render: (v: string) => <Tag>{v || "—"}</Tag>,
    },
    { title: "字幕条数", dataIndex: "cue_count", width: 100 },
    {
      title: "时长",
      dataIndex: "duration_ms",
      width: 90,
      render: (v: number) =>
        v == null ? "—" : `${(v / 1000).toFixed(1)}s`,
    },
    { title: "字符", dataIndex: "char_count", width: 80 },
    {
      title: "来源 TTS",
      dataIndex: "tts_job_id",
      width: 110,
      render: (v: number | null) =>
        v == null ? <span style={{ color: "#bbb" }}>—</span> : <Tag color="orange">#{v}</Tag>,
    },
    {
      title: "创建时间",
      dataIndex: "created_at",
      width: 170,
      render: (v: string) => (v ? new Date(v).toLocaleString() : "—"),
    },
    {
      title: "操作",
      width: 120,
      render: (_, row) => (
        <Space>
          <Tooltip title="下载 .srt">
            <Button
              size="small"
              icon={<DownloadOutlined />}
              onClick={() => void onDownload(row.id)}
            />
          </Tooltip>
          <Tooltip title="删除">
            <Button
              size="small"
              danger
              icon={<DeleteOutlined />}
              onClick={() => onDelete(row.id)}
            />
          </Tooltip>
        </Space>
      ),
    },
  ];

  return (
    <div style={{ padding: 24 }}>
      <Card
        title={
          <Space>
            <FileTextOutlined />
            <span>字幕</span>
          </Space>
        }
        extra={
          <Button icon={<ReloadOutlined />} onClick={() => void reload()}>
            刷新
          </Button>
        }
      >
        <Table
          rowKey="id"
          size="small"
          loading={loading}
          columns={columns}
          dataSource={rows}
          locale={{
            emptyText: (
              <Empty description="还没有字幕。可在内容详情或视频合成里生成。" />
            ),
          }}
          pagination={{
            current: page,
            pageSize,
            total,
            showSizeChanger: true,
            onChange: (p, ps) => {
              setPage(p);
              setPageSize(ps);
            },
          }}
        />
      </Card>
    </div>
  );
}
