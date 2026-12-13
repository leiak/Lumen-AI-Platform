"""P2-2:统一引用(citation)模型。

## 为什么要有这一层

项目里原本有三套各说各话的"来源"机制:

| 来源 | 正文里的标记 | 后端带出的结构 | 前端能溯源吗 |
|------|------------|---------------|-------------|
| 长期记忆(P2-1) | ``[记忆#12]`` | ``memory_citations`` | 有后端字段,前端还没渲染 |
| 知识库 RAG(M21) | **无编号** —— 一坨 markdown | 无 | 不能 —— 模型根本无法引用 |
| 联网搜索(M16) | ``[1] [2]`` | ``sources``(title/url/snippet) | 有列表,但和正文编号不是同一套体系 |

三套编号互不相认,模型在回答里引用了哪一条、前端要点开哪一条,两边对不上。
课程 lesson 07 要求的"引用契约"就是把这个口子补上:**所有检索片段带稳定
id,回答里的引用能反查回原文**。

## 统一约定

- 引用标记格式:``[<中文名>#<编号>]`` —— 例如 ``[记忆#12]`` / ``[知识#3]`` /
  ``[网页#2]``。正则见 :data:`CITATION_MARKER_RE`。
- ``citation_id`` 是**正文里出现的那个标记**(不含方括号),前端按它精确
  匹配,不需要理解编号语义。
- 编号语义按来源分两种:
  - **记忆**用 ``agent_memory_blocks.id`` —— 全局唯一且稳定,跨轮次可复现;
  - **知识 / 网页**用**本轮内的序号** —— chunk id 和 url 都不是短数字,
    硬塞进正文既长又易错。本轮内序号对"点开这一轮的回答看来源"够用。
- 解析正文里的标记是**确定性**的(正则),不调 LLM(lesson 38:
  判定与执行分离)。
"""
from __future__ import annotations

import re
from typing import Any, Dict, List, Optional

from pydantic import BaseModel, Field


class CitationKind:
    """引用来源种类。"""

    #: 长期记忆(recall / archival 层)。
    MEMORY = "memory"
    #: 知识库 RAG 片段。
    KNOWLEDGE = "knowledge"
    #: 联网搜索结果。
    WEB = "web"

    ALL = (MEMORY, KNOWLEDGE, WEB)


#: 每种来源在正文标记里用的中文名。
KIND_LABELS: Dict[str, str] = {
    CitationKind.MEMORY: "记忆",
    CitationKind.KNOWLEDGE: "知识",
    CitationKind.WEB: "网页",
}

#: 正文里引用标记的正则 —— ``[记忆#12]`` / ``[知识#3]`` / ``[网页#2]``。
CITATION_MARKER_RE = re.compile(r"\[(记忆|知识|网页)#(\d+)\]")

#: 引用清单里每条引用带的原文摘要长度(字符)。
#:
#: 引用清单会进 assistant message 的 msg_metadata 长期保存,不能太胖;
#: 但也得够看出"这条说的是啥",200 字够用。
CITATION_SNIPPET_CHARS = 200


class Citation(BaseModel):
    """一条引用(可溯源的检索片段)。

    Attributes:
        citation_id: 正文里出现的标记(不含方括号),如 ``记忆#12``。
            前端按它精确匹配,不需要理解编号语义。
        kind: 来源种类(memory / knowledge / web)。
        ref_id: 后端主键 —— 记忆是 ``agent_memory_blocks.id``,
            知识是向量库 chunk id,网页是 url。
        title: 人类可读的标题(记忆标签 / KB 名 + 文件名 / 网页标题)。
        snippet: 片段原文(前端点开后展示)。
        score: 相关性分数(有打分才有,没有就是 None)。
        url: 网页来源的链接(仅 web)。
    """

    citation_id: str
    kind: str
    ref_id: Optional[str] = None
    title: str = ""
    snippet: str = ""
    score: Optional[float] = None
    url: Optional[str] = None

    @classmethod
    def from_memory(cls, citation: Dict[str, Any]) -> "Citation":
        """从 ``MemoryContext.citations`` 的一条转成统一引用。

        记忆的 ``block_id`` 直接当编号 —— 它全局唯一且稳定,跨轮次可复现。
        """
        block_id = citation.get("block_id")
        label = str(citation.get("label") or "").strip()
        return cls(
            citation_id=f"{KIND_LABELS[CitationKind.MEMORY]}#{block_id}",
            kind=CitationKind.MEMORY,
            ref_id=str(block_id) if block_id is not None else None,
            # 标题带上前缀 —— 裸标签("fact")在 UI 上没头没尾。
            title=f"{KIND_LABELS[CitationKind.MEMORY]} · {label}" if label else "记忆",
            snippet=str(citation.get("snippet") or ""),
            score=citation.get("score"),
        )


class CitationListResponse(BaseModel):
    """引用列表 + 正文里实际出现过的标记。

    Attributes:
        citations: 本轮注入的全部引用。
        markers: 正文里**实际出现**过的引用标记(去重、保序)——
            只有这些才是模型真的引用了的,前端只该给这些加角标。
    """

    citations: List[Citation] = Field(default_factory=list)
    markers: List[str] = Field(default_factory=list)


def extract_markers(text: str) -> List[str]:
    """从正文里抽出引用标记(去重、保序)。

    确定性操作 —— 正则匹配,不调 LLM。

    Args:
        text: 模型回答正文。

    Returns:
        出现过的标记列表,例如 ``["记忆#12", "网页#2"]``。
    """
    if not text:
        return []
    seen: set[str] = set()
    out: List[str] = []
    for kind, num in CITATION_MARKER_RE.findall(text):
        marker = f"{kind}#{num}"
        if marker not in seen:
            seen.add(marker)
            out.append(marker)
    return out


__all__ = [
    "CITATION_MARKER_RE",
    "CITATION_SNIPPET_CHARS",
    "KIND_LABELS",
    "Citation",
    "CitationKind",
    "CitationListResponse",
    "extract_markers",
]
