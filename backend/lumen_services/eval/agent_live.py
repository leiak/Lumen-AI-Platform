"""P1-2 — Agent 评测的「活跑」模式(重新执行 agent 再打分)。

离线模式(``agent_runner.evaluate_dataset``)打的是**录好的**轨迹:便宜、
确定、适合当 CI 门禁,但它反映的是"录的那一刻"的行为 —— agent 逻辑改了
以后,离线基线不会自己跟着变,得手工导出新轨迹、往数据集里贴。

「活跑」把每条用例真的跑一遍:把任务发给真实的 ``/chat/stream`` 端点,
跑完从 ``agent_runs`` / ``agent_steps`` 把这一回合捞出来,再走**同一套**
``score_trajectory`` 打分。尺子没换 —— 活跑和离线打的是同一把尺子,只是
尺子量的是新跑出来的轨迹。

**为什么默认不跑活跑**:

- 活跑要模型(本地 Ollama 或云端),CI 里不一定有;
- 模型输出本身有随机性 —— 指标函数是确定性的(不调 LLM judge),但"同一份
  代码跑两次"未必得到同一条轨迹。所以活跑的结论要当"抽样体检"看,不能
  当"逐位可复现的断言"。

**一条用例一个会话**:每次都让端点新建 conversation。这样"这一回合属于
哪一行 ``agent_runs``"没有歧义 —— ``agent_runs`` 是**每轮**一行,一个会话
可能跑过多轮。

**执行器可注入**:``evaluate_dataset_live`` 只要求一个 ``executor`` 可调用
对象 —— 单元测试塞假的,CLI 塞真的 HTTP 执行器。这样"怎么打分"和"怎么把
agent 跑起来"两件事解耦:后者要真模型,前者不要。
"""
from __future__ import annotations

import json
import logging
from dataclasses import dataclass
from typing import Any, Callable, Dict, List, Optional, Sequence

from lumen_services.eval.agent_cases import (
    AgentCase,
    AgentEvalDataset,
    trajectory_from_run,
)
from lumen_services.eval.agent_metrics import (
    Trajectory,
    aggregate,
    score_trajectory,
)

logger = logging.getLogger(__name__)

#: 活跑请求的端点 —— 和前端 chat 页走的是同一条路径。
CHAT_STREAM_PATH = "/api/v1/chat/stream"


@dataclass
class LiveCaseResult:
    """一条用例的活跑结果。

    Attributes:
        case_id: 用例 id。
        run_id: 这一回合的 ``agent_runs.run_id``(trace_id)。
        conversation_id: 这一回合用的会话 id。
        trajectory: 拼好的轨迹(可以直接塞进数据集的 ``trajectory`` 字段)。
        error: 失败原因;``None`` 表示跑成功了。
    """

    case_id: str
    run_id: Optional[str] = None
    conversation_id: Optional[int] = None
    trajectory: Optional[Dict[str, Any]] = None
    error: Optional[str] = None

    @property
    def ok(self) -> bool:
        """跑成功了没(有轨迹且没报错)。"""
        return self.error is None and self.trajectory is not None


# ---------------------------------------------------------------------------
# SSE 解析
# ---------------------------------------------------------------------------


def parse_sse_events(text: str) -> List[Dict[str, Any]]:
    """把 SSE 响应体拆成事件列表。

    后端每个事件都是一行 ``data: {json}``。这里只取 ``data:`` 行,解析失败
    就跳过 —— 宁可少一个事件,也不要让整条用例挂掉(流已经收到一半了,
    前面的信息还是有用)。

    Args:
        text: SSE 响应体原文。

    Returns:
        事件 dict 列表(按到达顺序)。
    """
    events: List[Dict[str, Any]] = []
    for raw in (text or "").splitlines():
        line = raw.strip()
        if not line.startswith("data:"):
            continue
        payload = line[len("data:"):].strip()
        if not payload or payload == "[DONE]":
            continue
        try:
            obj = json.loads(payload)
        except (TypeError, ValueError):
            continue
        if isinstance(obj, dict):
            events.append(obj)
    return events


def find_event(
    events: Sequence[Dict[str, Any]],
    event_type: str,
) -> Optional[Dict[str, Any]]:
    """找出第一个 ``type`` 等于 ``event_type`` 的事件;没有就返回 ``None``。"""
    for event in events:
        if event.get("type") == event_type:
            return event
    return None


# ---------------------------------------------------------------------------
# 清理
# ---------------------------------------------------------------------------


def cleanup_live_run(
    *,
    conversation_id: Optional[int] = None,
    run_id: Optional[str] = None,
    session_factory: Optional[Callable[[], Any]] = None,
) -> Dict[str, int]:
    """清掉一次活跑留下的痕迹。

    删除顺序有讲究 —— 有一堆外键指着 ``messages`` / ``conversations``,
    顺序错了会撞 FK 约束:

    1. ``agent_steps``       —— 指向 ``agent_runs.run_id``
    2. ``agent_runs``       —— 指向 ``messages.id`` / ``conversations.id``
    3. ``llm_call_logs`` / ``embedding_call_logs`` —— 指向 messages / conversations
    4. ``agent_memory_blocks`` —— recall 层按 ``scope_key`` = 会话 id 存
    5. ``conversation_memories``
    6. ``agent_reflections`` —— 按 ``trial_id`` = run_id 存
    7. ``messages`` → 8. ``conversations``

    第 6 步尤其重要:``agent_reflections`` 是 P2-3 的"同类任务教训",不清掉
    的话**下一条用例会读到上一条用例总结出来的教训** —— 用例之间互相污染,
    分数就没法互相比较了。

    任何一张表都不存在 / 报错都跳过 —— 清理是"尽力而为",不该因为某张表缺
    了就把整次清理搞崩(清理失败只记日志)。

    Args:
        conversation_id: 要清的会话 id。
        run_id: 要清的运行 id。
        session_factory: 产出 DB session 的可调用对象,默认
            ``lumen_core.database.SessionLocal``。

    Returns:
        ``{表名: 删除行数}``。
    """
    from lumen_models.memory_block import MemoryScope

    if session_factory is None:
        from lumen_core.database import SessionLocal

        session_factory = SessionLocal

    deleted: Dict[str, int] = {}
    db = session_factory()
    try:
        from lumen_models.agent_run import AgentRunRecord, AgentStepRecord
        from lumen_models.chat import Conversation, Message
        from lumen_models.embedding_call_log import EmbeddingCallLog
        from lumen_models.llm_call_log import LLMCallLog
        from lumen_models.memory import ConversationMemory
        from lumen_models.memory_block import AgentMemoryBlock
        from lumen_models.reflection import AgentReflection

        def _delete(model: Any, *criteria: Any) -> None:
            # 一张表一次事务 —— 某张表删失败(表不存在 / FK 挡住)时 rollback
            # 掉自己那一条,后面的表照常删。攒到最后一次 commit 的话,
            # SQLAlchemy 一次报错就得整个 session rollback,后面的删除全废。
            try:
                count = (
                    db.query(model)
                    .filter(*criteria)
                    .delete(synchronize_session=False)
                )
                db.commit()
                deleted[model.__tablename__] = count
            except Exception:  # noqa: BLE001
                db.rollback()
                logger.debug(
                    "清理 %s 失败(忽略)", model.__tablename__, exc_info=True,
                )

        if run_id:
            _delete(AgentStepRecord, AgentStepRecord.run_id == run_id)
            _delete(AgentRunRecord, AgentRunRecord.run_id == run_id)
            _delete(AgentReflection, AgentReflection.trial_id == run_id)
        if conversation_id is not None:
            # llm_call_logs.message_id 也指着 messages —— 光按 conversation_id
            # 删会漏掉"会话 id 没写上、只写了 message_id"的那种行,后面删
            # messages 就会撞 FK。
            try:
                msg_ids = [
                    row_id
                    for (row_id,) in db.query(Message.id)
                    .filter(Message.conversation_id == conversation_id)
                    .all()
                ]
            except Exception:  # noqa: BLE001
                db.rollback()
                msg_ids = []
            if msg_ids:
                _delete(LLMCallLog, LLMCallLog.message_id.in_(msg_ids))
            _delete(LLMCallLog, LLMCallLog.conversation_id == conversation_id)
            _delete(
                EmbeddingCallLog,
                EmbeddingCallLog.conversation_id == conversation_id,
            )
            _delete(
                AgentMemoryBlock,
                AgentMemoryBlock.scope == MemoryScope.SESSION,
                AgentMemoryBlock.scope_key == str(conversation_id),
            )
            _delete(
                ConversationMemory,
                ConversationMemory.conversation_id == conversation_id,
            )
            _delete(Message, Message.conversation_id == conversation_id)
            _delete(Conversation, Conversation.id == conversation_id)
        db.commit()
    except Exception:  # noqa: BLE001
        db.rollback()
        logger.debug("活跑清理失败(忽略)", exc_info=True)
    finally:
        try:
            db.close()
        except Exception:  # noqa: BLE001
            pass
    return deleted


# ---------------------------------------------------------------------------
# 执行器
# ---------------------------------------------------------------------------


class ChatStreamExecutor:
    """用真实的 ``/chat/stream`` 端点跑一条用例。

    构造参数:

    - ``client`` —— 任何有 ``post(url, json=..., headers=...)`` 方法的对象;
      ``httpx.Client`` 和 ``fastapi.testclient.TestClient`` 都行。
    - ``headers`` —— 带 ``Authorization: Bearer ...`` 的请求头。
    - ``agent_id`` —— 被测的 agent;``None`` 表示用租户的默认模型。
    - ``keep_runs`` —— 是否保留这次跑出来的会话 / 运行记录。默认 ``False``:
      活跑是"体检",跑完应该把痕迹擦掉,不然 dev DB 会被几十个一次性会话
      淹掉(测试污染 dev DB 这个老问题)。要保留就开 ``--live-keep-runs``。
    """

    def __init__(
        self,
        *,
        client: Any,
        headers: Dict[str, str],
        agent_id: Optional[int] = None,
        path: str = CHAT_STREAM_PATH,
        session_factory: Optional[Callable[[], Any]] = None,
        keep_runs: bool = False,
    ) -> None:
        self._client = client
        self._headers = dict(headers or {})
        self._agent_id = agent_id
        self._path = path
        self._session_factory = session_factory
        self._keep_runs = keep_runs

    def _new_session(self):
        if self._session_factory is not None:
            return self._session_factory()
        from lumen_core.database import SessionLocal

        return SessionLocal()

    def execute(self, case: AgentCase) -> LiveCaseResult:
        """跑一条用例,返回轨迹(或者失败原因)。"""
        payload: Dict[str, Any] = {"message": case.task}
        if self._agent_id is not None:
            payload["agent_id"] = self._agent_id

        try:
            response = self._client.post(
                self._path, json=payload, headers=self._headers,
            )
        except Exception as exc:  # noqa: BLE001
            return LiveCaseResult(case_id=case.case_id, error=f"请求失败: {exc}")

        status = int(getattr(response, "status_code", 200) or 200)
        if status != 200:
            return LiveCaseResult(case_id=case.case_id, error=f"HTTP {status}")

        events = parse_sse_events(getattr(response, "text", "") or "")
        error_event = find_event(events, "error")
        if error_event is not None:
            return LiveCaseResult(
                case_id=case.case_id,
                error=str(error_event.get("content") or "流内报错"),
            )
        done_event = find_event(events, "done")
        if done_event is None:
            return LiveCaseResult(case_id=case.case_id, error="流里没有 done 事件")

        conversation_id = done_event.get("conversation_id")
        if conversation_id is None:
            return LiveCaseResult(
                case_id=case.case_id, error="done 事件里没有 conversation_id",
            )
        return self._collect(case.case_id, int(conversation_id))

    def _collect(self, case_id: str, conversation_id: int) -> LiveCaseResult:
        """按会话 id 把这一回合的运行记录捞出来,拼成轨迹。"""
        from lumen_models.agent_run import AgentRunRecord, AgentStepRecord

        db = self._new_session()
        try:
            run_row = (
                db.query(AgentRunRecord)
                .filter(
                    AgentRunRecord.conversation_id == conversation_id,
                    AgentRunRecord.trigger == "chat",
                )
                .order_by(AgentRunRecord.id.desc())
                .first()
            )
            if run_row is None:
                return LiveCaseResult(
                    case_id=case_id,
                    conversation_id=conversation_id,
                    error=f"会话 {conversation_id} 没有对应的 agent_runs 行",
                )
            steps = (
                db.query(AgentStepRecord)
                .filter(AgentStepRecord.run_id == run_row.run_id)
                .order_by(AgentStepRecord.seq.asc())
                .all()
            )
            trajectory = trajectory_from_run(run_row, steps)
            run_id = run_row.run_id
        finally:
            db.close()

        if not self._keep_runs:
            cleanup_live_run(
                conversation_id=conversation_id,
                run_id=run_id,
                session_factory=self._session_factory,
            )

        return LiveCaseResult(
            case_id=case_id,
            run_id=run_id,
            conversation_id=conversation_id,
            trajectory=trajectory,
        )


# ---------------------------------------------------------------------------
# 评测入口
# ---------------------------------------------------------------------------


def evaluate_dataset_live(
    dataset: AgentEvalDataset,
    *,
    executor: Any,
    only_case_ids: Optional[List[str]] = None,
) -> Dict[str, Any]:
    """活跑一整批用例并打分。

    返回结构跟离线 ``agent_runner.evaluate_dataset`` 一致(外加 ``errors``),
    这样 CLI / 报告层不用分两条路。

    Args:
        dataset: 评测数据集。
        executor: 执行一条用例的东西 —— 可以是**可调用对象**
            (``executor(case)``),也可以是带 ``execute(case)`` 方法的对象
            (``ChatStreamExecutor`` 就是这种)。返回 ``LiveCaseResult``。
        only_case_ids: 只跑这几条用例(``None`` = 全跑)。

    Returns:
        dict::

            {
              "cases": [ {case_id, category, run_id, metrics, applicable, notes}, ... ],
              "aggregate": {case_count, metrics, applicable, counts},
              "skipped": [case_id, ...],   # 没跑成的用例
              "errors": [ {case_id, error}, ... ],
            }
    """
    wanted = set(only_case_ids) if only_case_ids else None
    case_results: List[Dict[str, Any]] = []
    skipped: List[str] = []
    errors: List[Dict[str, str]] = []

    # executor 可以是函数,也可以是带 execute() 的对象(ChatStreamExecutor)。
    if callable(executor):
        runner = executor
    else:
        runner = getattr(executor, "execute", None)
    if runner is None:
        raise TypeError(
            "executor 要么是可调用对象,要么有 execute(case) 方法",
        )

    for case in dataset.cases:
        if wanted is not None and case.case_id not in wanted:
            continue
        try:
            result = runner(case)
        except Exception as exc:  # noqa: BLE001
            # 执行器炸了不算"这条用例的锅" —— 但这条用例确实没跑成,
            # 照样要记进 errors,不能静默跳过。
            result = LiveCaseResult(
                case_id=case.case_id, error=f"执行异常: {exc}",
            )
        if result.error is not None:
            errors.append({"case_id": case.case_id, "error": result.error})
            skipped.append(case.case_id)
            continue
        if result.trajectory is None:
            skipped.append(case.case_id)
            continue
        scored = score_trajectory(
            case.expectation,
            Trajectory.from_dict(result.trajectory),
            dataset.tool_aliases,
        )
        scored["case_id"] = case.case_id
        scored["category"] = case.category
        scored["run_id"] = result.run_id
        case_results.append(scored)

    return {
        "cases": case_results,
        "aggregate": aggregate(case_results),
        "skipped": skipped,
        "errors": errors,
    }


__all__ = [
    "CHAT_STREAM_PATH",
    "ChatStreamExecutor",
    "LiveCaseResult",
    "cleanup_live_run",
    "evaluate_dataset_live",
    "find_event",
    "parse_sse_events",
]
