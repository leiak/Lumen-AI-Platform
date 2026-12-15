"""AgentTraceWriter — 把一次 agent 回合落成 ``agent_runs`` + ``agent_steps``。

P0-2(2026-12-12)。为什么需要它:

``llm_call_logs`` 只记"模型被调了几次",不记"agent 这一回合干了哪几步"。
工具调用的顺序、每次工具的入参 / 出参摘要、最终是成功还是被截断 ——
这些在复盘和 agent 级评测(P1-1)里都是必需的。

设计约束(按优先级):

1. **写失败只告警,不阻塞主链路。** 用户聊天不能因为观测表写不进去而
   失败。所有 DB 操作都包在 try/except 里,失败只 ``logger.warning``。
2. **每步独立提交。** 一次 agent 回合可能跑几十秒,中途进程挂掉也要
   留下已完成的步骤 —— 所以每步一个独立 session + 一次 commit,
   而不是攒到最后一起写。
3. **步骤自足。** 不依赖 ``llm_call_logs`` 的行才能读懂:摘要直接存在
   步骤自己的 ``input_data`` / ``output_data`` 里。

写入路径是 ``lumen_api/v1/chat.py`` 的 ``/chat/stream``;写入的内容由
``lumen_services/chat_service.py`` 的两个回调提供:

- ``on_llm_step(step)``  —— 每调一次模型回调一次
- ``on_tool_step(step)`` —— 每执行一次工具回调一次
"""
from __future__ import annotations

import json
import logging
from datetime import datetime
from typing import Any, Callable, Dict, List, Optional

from lumen_models.agent_run import (
    AgentRunRecord,
    AgentRunState,
    AgentStepKind,
    AgentStepRecord,
    AgentStepStatus,
)

logger = logging.getLogger(__name__)

# 单个 JSON 字段里字符串的最大长度 —— 摘要字段不存全文,防止 agent_steps
# 被一次超长工具输出撑爆。完整内容去 llm_call_logs / 工具自己的表里看。
_MAX_STR = 1000
# 预览长度(给前端面板 / 评测看的那一截)
_PREVIEW_LEN = 200


def _jsonable(value: Any, *, max_str: int = _MAX_STR) -> Any:
    """把任意对象转成可写进 JSON 列的 Python 原生结构。

    - dict / list 递归处理
    - 其它对象走 ``str()``(避免 ORM / LangChain 对象进 JSON 列直接炸)
    - 字符串超过 ``max_str`` 就截断
    """
    if value is None or isinstance(value, (bool, int, float)):
        return value
    if isinstance(value, str):
        return value if len(value) <= max_str else value[:max_str] + "…"
    if isinstance(value, dict):
        return {str(k): _jsonable(v, max_str=max_str) for k, v in value.items()}
    if isinstance(value, (list, tuple, set)):
        return [_jsonable(v, max_str=max_str) for v in value]
    try:
        text = str(value)
    except Exception:  # noqa: BLE001
        return "<unserializable>"
    return text if len(text) <= max_str else text[:max_str] + "…"


class AgentTraceWriter:
    """一次 agent 回合的落库器。

    用法::

        writer = AgentTraceWriter(
            run_id=trace_id, tenant_id=..., conversation_id=..., agent_id=...,
            model_name="qwen2.5:7b", model_type="ollama", tool_count=2,
        )
        writer.start()
        seq = writer.record_llm_step(step)      # 每次模型调用
        writer.record_tool_step(step, parent_seq=seq)
        writer.finish(status=AgentRunState.SUCCESS, duration_ms=1234)

    所有方法在 DB 失败时返回 ``None`` / ``False`` 并打 warning 日志 ——
    调用方不需要 try/except。
    """

    def __init__(
        self,
        run_id: str,
        *,
        tenant_id: Optional[int] = None,
        user_id: Optional[int] = None,
        conversation_id: Optional[int] = None,
        message_id: Optional[int] = None,
        agent_id: Optional[int] = None,
        trigger: str = "chat",
        model_name: Optional[str] = None,
        model_type: Optional[str] = None,
        tool_count: int = 0,
        session_factory: Optional[Callable[[], Any]] = None,
    ):
        """
        Args:
            run_id: 回合 id —— 用 ``LLMCallContext.trace_id``,和
                ``llm_call_logs.trace_id`` 同源,方便按 trace join。
            tenant_id / user_id / conversation_id / message_id / agent_id:
                归属信息,都可为空(外部 widget 场景没有 user)。
            trigger: 触发来源(chat / widget / api …)。
            model_name / model_type: 本回合用的模型。
            tool_count: 本回合挂了几个工具(能力面)。
            session_factory: 产出 DB session 的可调用对象,默认
                ``lumen_core.database.SessionLocal``。测试注入用。
        """
        self.run_id = run_id
        self.tenant_id = tenant_id
        self.user_id = user_id
        self.conversation_id = conversation_id
        self.message_id = message_id
        self.agent_id = agent_id
        self.trigger = trigger
        self.model_name = model_name
        self.model_type = model_type
        self.tool_count = tool_count
        self._session_factory = session_factory

        # --- 内部计数器 ---
        self._seq = 0                # 回合内下一个步骤序号
        self._last_llm_seq: Optional[int] = None  # 最近一次 LLM 步的 seq
        self._step_count = 0
        self._tool_call_count = 0
        self._input_tokens = 0
        self._output_tokens = 0
        self._total_tokens = 0

    # ------------------------------------------------------------------
    # 内部工具
    # ------------------------------------------------------------------

    def _new_session(self):
        if self._session_factory is not None:
            return self._session_factory()
        from lumen_core.database import SessionLocal

        return SessionLocal()

    @staticmethod
    def _preview(value: Any) -> Optional[str]:
        """取一段短预览 —— 给前端面板和评测用。"""
        if value is None:
            return None
        text = value if isinstance(value, str) else str(value)
        if len(text) <= _PREVIEW_LEN:
            return text
        return text[:_PREVIEW_LEN] + "…"

    # ------------------------------------------------------------------
    # 生命周期
    # ------------------------------------------------------------------

    def start(self) -> bool:
        """建 ``agent_runs`` 主记录。返回是否真的写进去了。

        重复调用是安全的(同 ``run_id`` 已存在时跳过插入)。
        """
        db = None
        try:
            db = self._new_session()
            existing = (
                db.query(AgentRunRecord)
                .filter(AgentRunRecord.run_id == self.run_id)
                .first()
            )
            if existing is not None:
                logger.debug(
                    "agent_runs run_id=%s 已存在,跳过插入", self.run_id,
                )
                return False
            row = AgentRunRecord(
                run_id=self.run_id,
                tenant_id=self.tenant_id,
                user_id=self.user_id,
                conversation_id=self.conversation_id,
                message_id=self.message_id,
                agent_id=self.agent_id,
                trigger=self.trigger,
                status=AgentRunState.RUNNING,
                model_name=self.model_name,
                model_type=self.model_type,
                tool_count=self.tool_count,
                step_count=0,
                tool_call_count=0,
                started_at=datetime.utcnow(),
                extra=_jsonable({"trigger": self.trigger}),
            )
            db.add(row)
            db.commit()
            return True
        except Exception:  # noqa: BLE001
            logger.warning(
                "agent_runs 写入失败 run_id=%s(不影响主链路)",
                self.run_id, exc_info=True,
            )
            return False
        finally:
            if db is not None:
                try:
                    db.close()
                except Exception:  # noqa: BLE001
                    pass

    def finish(
        self,
        *,
        status: str = AgentRunState.SUCCESS,
        error_type: Optional[str] = None,
        error_message: Optional[str] = None,
        input_tokens: Optional[int] = None,
        output_tokens: Optional[int] = None,
        total_tokens: Optional[int] = None,
        duration_ms: Optional[int] = None,
        extra: Optional[Dict[str, Any]] = None,
    ) -> bool:
        """收尾 —— 更新主记录的状态 / 计数 / 用量。"""
        db = None
        try:
            db = self._new_session()
            row = (
                db.query(AgentRunRecord)
                .filter(AgentRunRecord.run_id == self.run_id)
                .first()
            )
            if row is None:
                logger.warning(
                    "agent_runs run_id=%s 不存在,跳过收尾", self.run_id,
                )
                return False
            row.status = status
            row.error_type = error_type
            row.error_message = error_message
            row.step_count = self._step_count
            row.tool_call_count = self._tool_call_count
            row.input_tokens = (
                input_tokens if input_tokens is not None else self._input_tokens
            )
            row.output_tokens = (
                output_tokens if output_tokens is not None else self._output_tokens
            )
            row.total_tokens = (
                total_tokens if total_tokens is not None else self._total_tokens
            )
            row.duration_ms = duration_ms
            row.ended_at = datetime.utcnow()
            if extra:
                merged = dict(row.extra or {})
                merged.update(_jsonable(extra))
                row.extra = merged
            db.commit()
            return True
        except Exception:  # noqa: BLE001
            logger.warning(
                "agent_runs 收尾失败 run_id=%s(不影响主链路)",
                self.run_id, exc_info=True,
            )
            return False
        finally:
            if db is not None:
                try:
                    db.close()
                except Exception:  # noqa: BLE001
                    pass

    # ------------------------------------------------------------------
    # 步骤
    # ------------------------------------------------------------------

    def record_step(
        self,
        *,
        kind: str,
        name: Optional[str] = None,
        status: str = AgentStepStatus.SUCCESS,
        input_data: Optional[Any] = None,
        output_data: Optional[Any] = None,
        tool_call_id: Optional[str] = None,
        llm_call_id: Optional[str] = None,
        parent_seq: Optional[int] = None,
        duration_ms: Optional[int] = None,
        error_message: Optional[str] = None,
    ) -> Optional[int]:
        """写一条步骤。返回该步骤的 ``seq``(失败返回 None)。

        Args:
            kind: ``AgentStepKind`` 里的一个值。
            name: 步骤名(工具名 / 模型名)。
            status: ``AgentStepStatus`` 里的一个值。
            input_data / output_data: 摘要,会做 JSON 化 + 截断。
            tool_call_id: 模型的 tool_call.id。
            llm_call_id: 对应的 ``llm_call_logs.call_id``。
            parent_seq: 父步骤 seq;None 时按 kind 推断(工具步挂到最近的
                一次 LLM 步下面)。
            duration_ms: 步骤耗时。
            error_message: 错误文本。
        """
        db = None
        seq = self._seq
        try:
            db = self._new_session()
            if parent_seq is None and kind == AgentStepKind.TOOL:
                parent_seq = self._last_llm_seq
            row = AgentStepRecord(
                run_id=self.run_id,
                seq=seq,
                parent_seq=parent_seq,
                kind=kind,
                name=str(name)[:128] if name else None,
                status=status,
                tool_call_id=tool_call_id,
                llm_call_id=llm_call_id,
                input_data=_jsonable(input_data),
                output_data=_jsonable(output_data),
                duration_ms=duration_ms,
                error_message=error_message,
            )
            db.add(row)
            db.commit()

            self._seq += 1
            self._step_count += 1
            if kind == AgentStepKind.TOOL:
                self._tool_call_count += 1
            if kind == AgentStepKind.LLM:
                self._last_llm_seq = seq
            return seq
        except Exception:  # noqa: BLE001
            logger.warning(
                "agent_steps 写入失败 run_id=%s kind=%s(不影响主链路)",
                self.run_id, kind, exc_info=True,
            )
            return None
        finally:
            if db is not None:
                try:
                    db.close()
                except Exception:  # noqa: BLE001
                    pass

    def record_llm_step(self, step: Dict[str, Any]) -> Optional[int]:
        """写一条 LLM 步。

        ``step`` 是 ``ChatService.stream_chat_messages`` 的
        ``on_llm_step`` 回调给的 dict。
        """
        if not isinstance(step, dict):
            return None
        ok = bool(step.get("ok", True))
        tool_calls = step.get("tool_calls") or []
        # 累计 token 用量 —— 一回合可能调多次模型,总用量才有意义
        usage = step.get("usage") or {}
        if isinstance(usage, dict):
            self._input_tokens += int(usage.get("input_tokens") or 0)
            self._output_tokens += int(usage.get("output_tokens") or 0)
            self._total_tokens += int(
                usage.get("total_tokens")
                or (int(usage.get("input_tokens") or 0) + int(usage.get("output_tokens") or 0))
            )
        return self.record_step(
            kind=AgentStepKind.LLM,
            name=step.get("model"),
            status=AgentStepStatus.SUCCESS if ok else AgentStepStatus.ERROR,
            input_data={
                "messages_count": step.get("messages_count"),
                "tool_names": [
                    tc.get("name") for tc in tool_calls if isinstance(tc, dict)
                ],
            },
            output_data={
                "content_chars": step.get("content_chars"),
                "content_preview": self._preview(step.get("content_preview")),
                "tool_calls": tool_calls,
                "usage": step.get("usage"),
            },
            llm_call_id=step.get("call_id"),
            duration_ms=step.get("duration_ms"),
            error_message=step.get("error"),
        )

    def record_tool_step(
        self,
        step: Dict[str, Any],
        *,
        parent_seq: Optional[int] = None,
    ) -> Optional[int]:
        """写一条工具步。

        ``step`` 是 ``ChatService._execute_tool_call`` 返回的 dict
        (``index`` / ``name`` / ``call_id`` / ``args`` / ``ok`` /
        ``error`` / ``duration_ms`` / ``result_preview``)。
        """
        if not isinstance(step, dict):
            return None
        ok = bool(step.get("ok", True))
        # P1-3:校验结论(verdict / violations)一起落库 —— 复盘和评测
        # 要能回答"这次工具结果有没有被判不合格"。
        verification = step.get("verification")
        output_data: Dict[str, Any] = {
            "result_preview": self._preview(step.get("result_preview")),
        }
        if isinstance(verification, dict):
            output_data["verification"] = verification
        return self.record_step(
            kind=AgentStepKind.TOOL,
            name=step.get("name"),
            status=AgentStepStatus.SUCCESS if ok else AgentStepStatus.ERROR,
            input_data={"args": step.get("args") or {}},
            output_data=output_data,
            tool_call_id=step.get("call_id"),
            parent_seq=parent_seq,
            duration_ms=step.get("duration_ms"),
            error_message=step.get("error"),
        )

    # ------------------------------------------------------------------
    # 只读快照(给 API / 测试用)
    # ------------------------------------------------------------------

    def snapshot(self) -> Dict[str, Any]:
        """返回 writer 的内部计数快照(不碰 DB)。"""
        return {
            "run_id": self.run_id,
            "seq": self._seq,
            "step_count": self._step_count,
            "tool_call_count": self._tool_call_count,
            "last_llm_seq": self._last_llm_seq,
            "input_tokens": self._input_tokens,
            "output_tokens": self._output_tokens,
            "total_tokens": self._total_tokens,
        }

    @property
    def step_count(self) -> int:
        """已写出的步骤数。"""
        return self._step_count

    @property
    def tool_call_count(self) -> int:
        """已写出的工具步数。"""
        return self._tool_call_count


__all__ = ["AgentTraceWriter", "_jsonable", "load_steps_payload"]


# agent_steps 表的 status → 前端 AgentStep.status
#   前端只要 "ok" / "error" / "running" 三种("skipped" 归到 "ok" ——
#   它是"这一步没跑",不是"这一步挂了")。
_STATUS_TO_FRONTEND = {
    "success": "ok",
    "error": "error",
    "skipped": "ok",
}


def _args_preview(args: Any, limit: int = 200) -> Optional[str]:
    """把工具入参压成一行预览 —— 与 SSE 的 ``args_preview`` 同格式。"""
    if not isinstance(args, dict) or not args:
        return None
    text = ", ".join(f"{k}={args[k]!r}" for k in sorted(args.keys()))
    if len(text) > limit:
        text = text[:limit] + "…"
    return text


def load_steps_payload(run_id: str) -> List[Dict[str, Any]]:
    """从 ``agent_steps`` 表重建前端要的 ``agent_steps`` 列表。

    前端 ``extractAgentSteps`` 读的是 ``message.metadata.agent_steps``
    (见 ``frontend/lib/chat-sse-utils.ts``),形状见
    ``frontend/types/chat.ts`` 的 ``AgentStep``。实时流式时这些步骤是
    SSE 事件累积出来的;**页面一刷新就没了** —— 这里把落库的
    ``agent_steps`` 行按同样的形状映射出来,让「执行过程」面板在刷新
    后照样能画出来。

    自己开 session 读:写入方(``AgentTraceWriter``)用的是另一个 session,
    而请求侧的 db session 在 MySQL REPEATABLE READ 下,快照是第一次读
    时定的 —— 看不到别的 session 刚提交的行。

    Args:
        run_id: 回合 id(单智能体路径上就是 trace_id)。

    Returns:
        前端 AgentStep 形状的 dict 列表(空列表 = 这一回合没有步骤)。
    """
    from lumen_core.database import SessionLocal

    db = SessionLocal()
    try:
        rows = (
            db.query(AgentStepRecord)
            .filter(AgentStepRecord.run_id == run_id)
            .order_by(AgentStepRecord.seq.asc())
            .all()
        )
        # 序号:LLM 步按出现顺序编号;工具步按"同一轮里的第几个工具"编号
        # (父步骤 parent_seq 相同 = 同一轮)。
        llm_index = 0
        tool_index: Dict[int, int] = {}
        out: List[Dict[str, Any]] = []
        for row in rows:
            output = row.output_data if isinstance(row.output_data, dict) else {}
            input_data = row.input_data if isinstance(row.input_data, dict) else {}
            payload: Dict[str, Any] = {
                "kind": row.kind,
                "name": row.name,
                "status": _STATUS_TO_FRONTEND.get(row.status, "ok"),
            }
            if row.tool_call_id:
                payload["call_id"] = row.tool_call_id
            if row.duration_ms is not None:
                payload["duration_ms"] = row.duration_ms
            if row.error_message:
                payload["error"] = row.error_message

            if row.kind == AgentStepKind.LLM:
                payload["index"] = llm_index
                llm_index += 1
                usage = output.get("usage")
                if isinstance(usage, dict):
                    for key in ("input_tokens", "output_tokens", "total_tokens"):
                        value = usage.get(key)
                        if isinstance(value, (int, float)):
                            payload[key] = int(value)
                tool_calls = output.get("tool_calls")
                payload["tool_call_count"] = (
                    len(tool_calls) if isinstance(tool_calls, list) else 0
                )
            elif row.kind == AgentStepKind.TOOL:
                parent = row.parent_seq if row.parent_seq is not None else -1
                payload["index"] = tool_index.get(parent, 0)
                tool_index[parent] = payload["index"] + 1
                preview = _args_preview(input_data.get("args"))
                if preview:
                    payload["args_preview"] = preview
                result_preview = output.get("result_preview")
                if result_preview:
                    payload["result_preview"] = str(result_preview)
                verification = output.get("verification")
                if isinstance(verification, dict):
                    payload["verification"] = verification
            out.append(payload)
        return out
    except Exception:  # noqa: BLE001
        logger.warning(
            "agent_steps 读取失败 run_id=%s(不影响主链路)", run_id, exc_info=True,
        )
        return []
    finally:
        try:
            db.close()
        except Exception:  # noqa: BLE001
            pass


def dumps_compact(value: Any) -> str:
    """把摘要 dict 压成紧凑 JSON 字符串(调试 / 日志用)。"""
    try:
        return json.dumps(_jsonable(value), ensure_ascii=False, separators=(",", ":"))
    except Exception:  # noqa: BLE001
        return "<unserializable>"
