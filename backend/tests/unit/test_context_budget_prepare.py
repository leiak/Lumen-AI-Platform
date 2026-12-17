"""S5 在 ``ChatFeatureService.prepare()`` 上的接线测试。

锁的是**接线**这一层(降级算法本身在 ``test_context_budget.py``):

1. **默认关** —— 开关关着时,prompt 逐字节不变(H1);
2. **per-agent 三态** —— NULL 继承全局 / True 强制开 / False 强制关;
3. **降级真的改了 prompt** —— 历史被压成摘要、附件被丢掉;
4. **引用清单跟着裁** —— 被砍掉的召回记忆,它的引用号不许还留在
   清单里(否则模型能引用一个它从没见过的片段)。
"""
from __future__ import annotations

import os
import sys
from typing import Any, Dict, List
from unittest.mock import MagicMock, patch

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(__file__))))

import pytest


@pytest.fixture
def feats():
    from lumen_services.chat_features import ChatFeatureService

    return ChatFeatureService(db=None, tenant_id=1)


def _request(**overrides: Any):
    from lumen_schemas.chat import ChatRequest

    base: Dict[str, Any] = {"message": "现在门店情况怎么样?"}
    base.update(overrides)
    return ChatRequest(**base)


def _history(n: int = 10, size: int = 300) -> List[Dict[str, str]]:
    return [
        {
            "role": "user" if i % 2 == 0 else "assistant",
            "content": f"第{i}轮" + "内" * size,
        }
        for i in range(n)
    ]


def _memory_context():
    """一段带引用号的召回记忆(两条)。"""
    from lumen_services.memory_context import MemoryContext

    return MemoryContext(
        retrieved_text=(
            "【相关记忆】\n"
            "以下记忆与当前问题相关,仅作参考:\n\n"
            "[记忆#100] 用户是华东区店长\n"
            "[记忆#101] 门店在杭州\n\n"
            "引用记忆时,请在回答里标注对应编号(例如 [记忆#12]),便于溯源。"
        ),
        citation_ids=[100, 101],
        citations=[
            {"block_id": 100, "label": "role", "snippet": "用户是华东区店长"},
            {"block_id": 101, "label": "city", "snippet": "门店在杭州"},
        ],
    )


class _Agent:
    """最小的 agent 替身 —— 只带 S5 要读的那个字段。"""

    def __init__(self, flag: Any = None):
        self.context_budget_enforced = flag


class TestEnforcementOffByDefault:
    def test_prompt_unchanged_when_switch_is_off(self, feats):
        from lumen_core.config import settings

        ctx = feats.prepare(history=_history(), request=_request())

        # 默认开关是关的 —— 历史一条不少,也没有降级详情
        assert ctx.degradation == {}
        assert len(ctx.messages) == len(_history()) + 1

    def test_per_agent_true_forces_enforcement_on(self, feats):
        from lumen_core.config import settings

        with patch.object(settings, "AGENT_CONTEXT_BUDGET_TOKENS", 50):
            ctx = feats.prepare(
                history=_history(),
                request=_request(),
                agent=_Agent(True),
            )

        assert ctx.degradation != {}
        assert len(ctx.messages) < len(_history()) + 1

    def test_per_agent_false_forces_enforcement_off(self, feats):
        from lumen_core.config import settings

        with patch.object(settings, "AGENT_CONTEXT_BUDGET_TOKENS", 50), patch.object(
            settings, "AGENT_CONTEXT_BUDGET_ENFORCED", True
        ):
            ctx = feats.prepare(
                history=_history(),
                request=_request(),
                agent=_Agent(False),
            )

        assert ctx.degradation == {}
        assert len(ctx.messages) == len(_history()) + 1


class TestEnforcementApplies:
    def test_history_is_summarized_into_a_system_message(self, feats):
        from lumen_core.config import settings
        from langchain_core.messages import SystemMessage

        with patch.object(settings, "AGENT_CONTEXT_BUDGET_TOKENS", 100), patch.object(
            settings, "AGENT_CONTEXT_BUDGET_ENFORCED", True
        ):
            ctx = feats.prepare(history=_history(), request=_request())

        assert ctx.degradation != {}
        assert ctx.degradation["tokens_before"] > ctx.degradation["tokens_after"]
        summaries = [
            m for m in ctx.messages
            if isinstance(m, SystemMessage) and "历史摘要" in str(m.content)
        ]
        assert len(summaries) == 1
        # 当前消息永远在最后
        assert str(ctx.messages[-1].content) == "现在门店情况怎么样?"

    def test_attachment_section_is_dropped_when_over_budget(self, feats):
        from lumen_core.config import settings
        from lumen_schemas.chat import AttachmentRef

        with patch.object(settings, "AGENT_CONTEXT_BUDGET_TOKENS", 50), patch.object(
            settings, "AGENT_CONTEXT_BUDGET_ENFORCED", True
        ):
            ctx = feats.prepare(
                history=_history(),
                request=_request(
                    attachments=[
                        AttachmentRef(
                            file_id="x", name="a.txt", size=1,
                            mime_type="text/plain",
                            content_text="附件正文" * 200,
                        )
                    ],
                ),
            )

        assert ctx.degradation != {}
        assert "附件正文" not in "".join(str(m.content) for m in ctx.messages)

    def test_recalled_memory_shrinks_and_citations_follow(self, feats):
        from lumen_core.config import settings

        feats._build_memory = MagicMock(return_value=_memory_context())

        with patch.object(settings, "AGENT_CONTEXT_BUDGET_TOKENS", 20), patch.object(
            settings, "AGENT_CONTEXT_BUDGET_ENFORCED", True
        ):
            ctx = feats.prepare(
                history=[],
                request=_request(),
                agent=_Agent(True),
            )

        assert ctx.degradation != {}
        blob = "".join(str(m.content) for m in ctx.messages)
        # 只剩一条召回记忆(脚注里的示例编号不算 —— 它不是条目)
        assert len([ln for ln in blob.split("\n") if ln.startswith("[记忆#")]) == 1
        # 被砍掉的那条的引用号不许还在清单里
        citation_ids = [c["citation_id"] for c in ctx.citations]
        assert "记忆#101" not in citation_ids
        assert len(ctx.memory_citations) == len(
            [c for c in ctx.memory_citations if c["block_id"] == 100]
        )


class TestWidgetPath:
    """widget 外部聊天路径(``chat_service.py``)自己拼 system message ——
    降级也自己装一遍。规则跟管线 B 是同一套,这里锁住「widget 路径
    真的会降级」这件事(别只改了管线 B 就以为全覆盖了)。
    """

    def test_widget_recalled_memory_shrinks(self):
        from lumen_core.config import settings
        from lumen_services.chat_service import _enforce_widget_context_budget

        tagged = (
            '<lumen-source source="retrieved_memory">\n'
            "[记忆#1] 用户是华东区店长\n"
            "[记忆#2] 门店在杭州\n"
            "</lumen-source>"
        )
        system_messages = [
            {"role": "system", "content": "persona"},
            {"role": "system", "content": tagged},
        ]
        section_keys = ["core_memory", "recalled_memory"]
        section_map = {"core_memory": 6, "recalled_memory": len(tagged)}

        with patch.object(settings, "AGENT_CONTEXT_BUDGET_TOKENS", 20):
            new_system, new_history, degradation = (
                _enforce_widget_context_budget(
                    system_messages=system_messages,
                    section_keys=section_keys,
                    history=[],
                    section_map=section_map,
                )
            )

        assert degradation != {}
        blob = "".join(str(m["content"]) for m in new_system)
        # persona(承重段)原样保留
        assert "persona" in blob
        # 召回记忆被裁到只剩一条
        assert len([ln for ln in blob.split("\n") if ln.startswith("[记忆#")]) == 1

    def test_widget_history_is_summarized_into_system_message(self):
        from lumen_core.config import settings
        from lumen_services.chat_service import _enforce_widget_context_budget

        with patch.object(settings, "AGENT_CONTEXT_BUDGET_TOKENS", 50):
            new_system, new_history, degradation = (
                _enforce_widget_context_budget(
                    system_messages=[],
                    section_keys=[],
                    history=_history(),
                    section_map={"current_message": 10},
                )
            )

        assert degradation != {}
        # 摘要挪到 system 段末尾(别夹在对话中间)
        assert any(
            "历史摘要" in str(m.get("content", "")) for m in new_system
        )
        # 保留的轮次里没有 system 角色
        assert all(h["role"] in ("user", "assistant") for h in new_history)
