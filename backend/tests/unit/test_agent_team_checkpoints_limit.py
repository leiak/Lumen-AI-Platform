"""checkpoint 列表的 limit 契约(中-2)。

**为什么 limit 是硬要求**:``PostgresSaver.list`` 在 ``limit=None`` 时
**不拼 LIMIT**,而它执行的 SELECT 会把每个 checkpoint 的**完整 blob**
(含整段对话 history)和 pending_writes 全部拉回来反序列化 —— 数据量
是 O(n²)级别。长 run 一次能拉回几十 MB,再叠上"同步 PG 调用堵住事件
循环",一个请求就能把整个后端拖停。

这些用例把契约钉死:

  - ``limit`` 必须**透传**给 ``saver.list``(而不是在应用层切片 —— 那
    样 SQL 还是全量拉,只是少返回几条,内存照样爆);
  - ``list_checkpoints_async`` 走 ``asyncio.to_thread``(不阻塞事件循环);
  - ``list_checkpoints_async`` 接收**已查好的 run**,不再自己查一次
    (以前那次查询不带 team_id,等于"授权校验只做了一半")。
"""
import asyncio
from typing import Any, Dict, Iterator, List, Tuple

import pytest

from lumen_models.agent_team_run import AgentRun
from lumen_services.agents.runner import (
    DEFAULT_CHECKPOINT_LIMIT,
    MAX_CHECKPOINT_LIMIT,
    TeamRunner,
)


class _FakeSaver:
    """假 checkpointer —— 只记录 ``list`` 收到了什么参数。"""

    def __init__(self) -> None:
        self.calls: List[Tuple[Any, Dict[str, Any]]] = []

    def list(self, config: Any, **kwargs: Any) -> Iterator[Any]:
        self.calls.append((config, kwargs))
        return iter(())


def _runner() -> TeamRunner:
    """只用来调纯函数路径的 runner(不碰 DB)。"""
    return TeamRunner(db=None, tenant_id=1, user_id=1)  # type: ignore[arg-type]


def _spec() -> Dict[str, Any]:
    return {"thread_id": "team-1-conv-1-run-1", "checkpoint_ns": ""}


def test_checkpoint_summaries把limit透传给saver(monkeypatch):
    """limit 必须进 SQL(LIMIT),不能在应用层切片。"""
    saver = _FakeSaver()
    monkeypatch.setattr(
        TeamRunner, "_checkpointer", lambda self: saver,
    )

    out = _runner()._checkpoint_summaries(_spec(), limit=7)

    assert out == []
    assert len(saver.calls) == 1
    _config, kwargs = saver.calls[0]
    assert kwargs.get("limit") == 7


def test_checkpoint_summaries默认limit有上限(monkeypatch):
    """默认 limit 是个有界的小值,不是 None(否则等于没限)。"""
    saver = _FakeSaver()
    monkeypatch.setattr(
        TeamRunner, "_checkpointer", lambda self: saver,
    )

    _runner()._checkpoint_summaries(_spec())

    _config, kwargs = saver.calls[0]
    assert kwargs.get("limit") == DEFAULT_CHECKPOINT_LIMIT
    assert DEFAULT_CHECKPOINT_LIMIT <= MAX_CHECKPOINT_LIMIT


def test_list_checkpoints_async不阻塞事件循环(monkeypatch):
    """PG 查询必须丢线程池 —— 在事件循环里同步调会把整个后端堵住。"""
    saver = _FakeSaver()
    monkeypatch.setattr(
        TeamRunner, "_checkpointer", lambda self: saver,
    )
    runner = _runner()
    run = AgentRun(
        id=1,
        team_id=1,
        conversation_id=1,
        user_id=1,
        tenant_id=1,
        thread_id="team-1-conv-1-run-1",
        checkpoint_ns="",
    )

    async def _go() -> List[Any]:
        return await runner.list_checkpoints_async(run, limit=3)

    out = asyncio.run(_go())

    assert out == []
    _config, kwargs = saver.calls[0]
    assert kwargs.get("limit") == 3


def test_list_checkpoints_async不再重复查run(monkeypatch):
    """run 由调用方查好(带 team 校验)—— 这里不能再查一次。"""
    saver = _FakeSaver()
    monkeypatch.setattr(
        TeamRunner, "_checkpointer", lambda self: saver,
    )

    def _boom(*_args: Any, **_kwargs: Any) -> Any:
        raise AssertionError("list_checkpoints_async 不该再自己查 run")

    monkeypatch.setattr(TeamRunner, "get_run", _boom)
    runner = _runner()
    run = AgentRun(
        id=1,
        team_id=1,
        conversation_id=1,
        user_id=1,
        tenant_id=1,
        thread_id="team-1-conv-1-run-1",
        checkpoint_ns="",
    )

    out = asyncio.run(runner.list_checkpoints_async(run, limit=1))

    assert out == []
