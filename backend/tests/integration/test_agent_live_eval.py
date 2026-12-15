"""backend/tests/integration/test_agent_live_eval.py — P1-2 活跑模式的端到端测试。

**默认跳过** —— 活跑要真模型(本地 Ollama 或云端),CI 里没有模型。

打开方式::

    LUMEN_LIVE_EVAL_TEST=1 LUMEN_LIVE_EVAL_AGENT_ID=865 \
        cd backend && pytest tests/integration/test_agent_live_eval.py -v

被测 agent 得指向一个连得上的模型 —— 本机 Ollama 里的 ``qwen2.5:0.5b`` /
``qwen2.5:3b`` 都行(对应的 agent 在 DB 里,``model_configs`` 里要有
ollama 那一行,否则会用租户默认模型)。

跑完不留痕迹:执行器默认把这一回合的会话 / 运行记录清掉(``keep_runs=False``)。
"""
from __future__ import annotations

import os
import uuid

import pytest

from lumen_services.eval.agent_cases import AgentEvalDataset
from lumen_services.eval.agent_live import ChatStreamExecutor, evaluate_dataset_live


_LIVE_ENABLED = bool(os.getenv("LUMEN_LIVE_EVAL_TEST"))
_AGENT_ID = os.getenv("LUMEN_LIVE_EVAL_AGENT_ID")

pytestmark = pytest.mark.skipif(
    not _LIVE_ENABLED or not _AGENT_ID,
    reason="活跑要真模型;设 LUMEN_LIVE_EVAL_TEST=1 + LUMEN_LIVE_EVAL_AGENT_ID 才跑",
)


def _dataset() -> AgentEvalDataset:
    """一条不需要工具的用例 —— 只验证"活跑链路通",不验证模型聪不聪明。"""
    return AgentEvalDataset.from_dict(
        {
            "name": "live-integration",
            "cases": [
                {
                    "case_id": "greet_001",
                    "task": "用一句话介绍你自己",
                    "expectation": {"answer_keywords": ["我"]},
                },
            ],
        }
    )


def test_live_case_end_to_end(tmp_user):
    """真跑一遍 /chat/stream,拿到轨迹,打分,清痕迹。"""
    from fastapi.testclient import TestClient

    from lumen_main import app
    from lumen_services.auth_service import AuthService

    token = AuthService.create_token(tmp_user)
    dataset = _dataset()

    # **不要**用 ``with TestClient(app)`` —— 那会再跑一遍 app 的 lifespan,
    # 而 conftest 在 import 时已经跑过一次了:里面的 APScheduler 还绑着上一个
    # (已关闭的)事件循环,再注册任务会抛 "Event loop is closed"。
    # 迁移副作用 conftest 已经做过了,这里直接发请求就行。
    client = TestClient(app)
    executor = ChatStreamExecutor(
        client=client,
        headers={"Authorization": f"Bearer {token}"},
        agent_id=int(_AGENT_ID or 0),
    )
    result = evaluate_dataset_live(dataset, executor=executor)

    assert result["errors"] == [], result["errors"]
    assert len(result["cases"]) == 1
    scored = result["cases"][0]
    # 模型答了就有答案;关键词命中取决于模型,只断言"有这一步"。
    assert scored["metrics"]["task_success"] >= 0.0
    assert scored["run_id"]
    assert uuid.UUID(scored["run_id"])  # run_id 是 trace_id(uuid4)


def test_live_run_leaves_no_residue(tmp_user):
    """默认跑完不留会话 / 运行记录 —— 免得活跑把 dev DB 淹了。"""
    from fastapi.testclient import TestClient

    from lumen_core.database import SessionLocal
    from lumen_main import app
    from lumen_models.agent_run import AgentRunRecord
    from lumen_models.chat import Conversation
    from lumen_services.auth_service import AuthService

    token = AuthService.create_token(tmp_user)
    dataset = _dataset()

    client = TestClient(app)
    executor = ChatStreamExecutor(
        client=client,
        headers={"Authorization": f"Bearer {token}"},
        agent_id=int(_AGENT_ID or 0),
    )
    live_result = executor.execute(dataset.cases[0])

    assert live_result.ok, live_result.error

    db = SessionLocal()
    try:
        run_row = (
            db.query(AgentRunRecord)
            .filter(AgentRunRecord.run_id == live_result.run_id)
            .first()
        )
        assert run_row is None
        conv_row = (
            db.query(Conversation)
            .filter(Conversation.id == live_result.conversation_id)
            .first()
        )
        assert conv_row is None
    finally:
        db.close()
