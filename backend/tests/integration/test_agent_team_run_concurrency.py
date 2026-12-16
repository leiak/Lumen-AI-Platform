"""AgentRun ``/runs`` 面的并发 / 断连回归测试(阻断-2、高-3、高-4)。

``GET /runs/{rid}/stream`` 这条路上有三处耦合,改错任何一个都会出现
「同一个 run 被跑两遍」或「run 永远停在 running」:

  - **执行锁**:同一个 run 同时只允许一个执行流。锁必须**跟着图的
    执行走**,不能跟着 SSE 连接走 —— 客户端一断就把锁放掉,第二个订
    阅者就能并发启动第二张图(同一个 ``thread_id`` → checkpoint 互相
    覆盖 + 重复写 message)。
  - **后台图线程**:图在独立线程里跑(同步 saver 只能这么用),线程
    自己开 DB session、自己落终态 —— 请求级 session 不是线程安全的。
  - **HiTL 决策**:两个并发 ``POST /resume`` 不能都基于同一份旧状态
    写决策(``SELECT ... FOR UPDATE`` 串行化)。

这些用例把契约钉死。
"""
import asyncio
import os
import sys
import threading
import time
import uuid
from typing import Any, Callable, List, Optional

import pytest
from fastapi.testclient import TestClient
from unittest.mock import MagicMock, patch

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(__file__))))

from tests.conftest import delete_fk_dependents  # noqa: E402

# Transitive SQLAlchemy imports — FK 目标要注册进 Base.metadata。
from lumen_models.external_app import ExternalApp, ExternalVisitor  # noqa: F401


# ---------------------------------------------------------------------------
# Fixtures / helpers
# ---------------------------------------------------------------------------

@pytest.fixture(scope="module", autouse=True)
def _require_checkpointer():
    """checkpointer 不可用就整份 skip(而不是让测试假绿)。"""
    from lumen_core.checkpointer import CheckpointerService
    from lumen_core.config import settings

    if not settings.LANGGRAPH_CHECKPOINT_ENABLED:
        pytest.skip("LANGGRAPH_CHECKPOINT_ENABLED=false — 跳过 checkpointer 测试")
    try:
        CheckpointerService.get()
    except Exception as exc:  # noqa: BLE001
        pytest.skip(f"checkpointer 不可用: {exc}")


@pytest.fixture
def client():
    from lumen_main import app

    return TestClient(app)


@pytest.fixture
def auth_header(tmp_user):
    from lumen_services.auth_service import create_access_token

    token = create_access_token(
        data={"sub": tmp_user.username, "user_id": tmp_user.id}
    )
    return {"Authorization": f"Bearer {token}"}


@pytest.fixture
def team_setup():
    """建一个 team(manager + 1 worker),tenant=1。"""
    from lumen_core.database import SessionLocal
    from lumen_models.agent import Agent
    from lumen_models.agent_team import AgentTeam, AgentTeamMember

    db = SessionLocal()
    manager = worker = team = member = None
    try:
        suffix = uuid.uuid4().hex[:8]
        manager = Agent(
            name=f"conc-mgr-{suffix}", description="manager",
            prompt_template="You manage.", model_name="qwen2.5:0.5b",
            tenant_id=1, is_active=True,
        )
        worker = Agent(
            name=f"conc-w-{suffix}", description="worker",
            prompt_template="You are W.", model_name="qwen2.5:0.5b",
            tenant_id=1, is_active=True,
        )
        db.add_all([manager, worker])
        db.commit()
        for a in (manager, worker):
            db.refresh(a)

        team = AgentTeam(
            name=f"conc-team-{suffix}", description="concurrency test team",
            manager_agent_id=manager.id, tenant_id=1, is_active=True,
            route_policy="manager_decides",
        )
        db.add(team)
        db.commit()
        db.refresh(team)

        member = AgentTeamMember(
            team_id=team.id, agent_id=worker.id, role="w", is_active=True,
        )
        db.add(member)
        db.commit()
        db.refresh(member)

        yield {
            "team": team, "manager": manager, "worker": worker,
            "member": member,
        }
    finally:
        try:
            _cleanup(team.id, [manager.id, worker.id])
        finally:
            db.close()


def _cleanup(team_id: int, agent_ids: Optional[List[int]] = None) -> None:
    """删掉测试产生的 run / conversation / member / team / agent。

    删除顺序被 FK 逼出来的,不能改(``conversations.last_run_id`` 反指
    ``agent_team_runs.id``,不置 NULL 删 run 会撞 MySQL 1451)。
    """
    from lumen_core.database import SessionLocal
    from lumen_models.agent_team import (
        AgentTeam,
        AgentTeamMember,
        AgentTeamRoute,
    )
    from lumen_models.agent_team_run import AgentRun
    from lumen_models.chat import Conversation, Message

    db = SessionLocal()
    try:
        runs = db.query(AgentRun).filter(AgentRun.team_id == team_id).all()
        # 先等后台图线程收工:它还在往 messages 里写 run_id,run 行被
        # 删掉之后那条 INSERT 会撞 FK 1452。
        _wait_for_runs_settled(db, team_id)
        runs = db.query(AgentRun).filter(AgentRun.team_id == team_id).all()
        run_ids = [r.id for r in runs]
        conv_ids = {r.conversation_id for r in runs}
        thread_ids = [r.thread_id for r in runs if r.thread_id]

        # 先清**引用** conversations / messages / agents / agent_teams 的
        # 日志与附属表 —— 它们有 FK 指向上面那些表,不先删的话删
        # conversation / agent 会撞 MySQL 1451,清理直接失败,垃圾留在
        # dev DB 里。
        delete_fk_dependents(
            db,
            conv_ids=conv_ids,
            run_ids=run_ids,
            agent_ids=set(agent_ids or []),
            team_id=team_id,
        )

        if run_ids:
            db.query(Message).filter(Message.run_id.in_(run_ids)).delete(
                synchronize_session=False
            )
        if conv_ids:
            db.query(Message).filter(
                Message.conversation_id.in_(conv_ids)
            ).delete(synchronize_session=False)
        if conv_ids:
            db.query(Conversation).filter(
                Conversation.id.in_(conv_ids)
            ).update(
                {Conversation.last_run_id: None}, synchronize_session=False
            )
        if run_ids:
            db.query(AgentRun).filter(AgentRun.id.in_(run_ids)).delete(
                synchronize_session=False
            )
        if conv_ids:
            db.query(Conversation).filter(
                Conversation.id.in_(conv_ids)
            ).delete(synchronize_session=False)
        db.query(AgentTeamRoute).filter(
            AgentTeamRoute.team_id == team_id
        ).delete(synchronize_session=False)
        db.query(AgentTeamMember).filter(
            AgentTeamMember.team_id == team_id
        ).delete(synchronize_session=False)
        db.query(AgentTeam).filter(AgentTeam.id == team_id).delete(
            synchronize_session=False
        )
        if agent_ids:
            from lumen_models.agent import (
                Agent,
                AgentKnowledgeBase,
                AgentTool,
            )

            ids = list(agent_ids)
            db.query(AgentTool).filter(AgentTool.agent_id.in_(ids)).delete(
                synchronize_session=False
            )
            db.query(AgentKnowledgeBase).filter(
                AgentKnowledgeBase.agent_id.in_(ids)
            ).delete(synchronize_session=False)
            db.query(Agent).filter(Agent.id.in_(ids)).delete(
                synchronize_session=False
            )
        db.commit()
    except Exception:
        db.rollback()
        raise
    finally:
        db.close()

    _cleanup_checkpoints(thread_ids)


def _wait_for_runs_settled(db, team_id: int, timeout: float = 15.0) -> None:
    """等这个团队的 run 都不再是 running(后台线程收工了)。

    测试里我们会**主动断开** SSE,后台图线程还会继续跑一会儿 —— 它
    还在往 ``messages`` 里写 ``run_id``。fixture 清理如果先把 run 行
    删了,那条 INSERT 就会撞 FK 1452。
    """
    from lumen_models.agent_team_run import AgentRun

    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        running = (
            db.query(AgentRun)
            .filter(
                AgentRun.team_id == team_id,
                AgentRun.status == "running",
            )
            .count()
        )
        if running == 0:
            return
        time.sleep(0.2)


def _cleanup_checkpoints(thread_ids: List[str]) -> None:
    """删掉 PG 侧的 LangGraph checkpoint(按 thread_id)。"""
    if not thread_ids:
        return
    try:
        from lumen_core.checkpointer import CheckpointerService

        saver = CheckpointerService.get()
        for tid in thread_ids:
            saver.delete_thread(tid)
    except Exception as exc:  # noqa: BLE001
        print(f"WARNING: checkpoint cleanup failed for {thread_ids}: {exc}")


def _slow_llm(chosen_agent_ids: List[int], delay: float):
    """patch 掉 ManagerDecider + AgentService,并让 worker 慢下来。

    worker 的 ``chat`` 里 sleep —— 给我们留一个「图正在跑」的窗口,
    好观察锁的归属和终态落地时机。
    """
    decider = patch("lumen_services.agents.state_graph.ManagerDecider")
    service = patch("lumen_services.agents.state_graph.AgentService")
    d = decider.start()
    d.return_value.ask.return_value = MagicMock(
        chosen_agent_ids=chosen_agent_ids,
        reasoning="stub reasoning", aggregator_prompt=None,
    )
    s = service.start()

    def _slow_chat(*args: Any, **kwargs: Any) -> str:
        time.sleep(delay)
        return "stub answer"

    s.return_value.chat.side_effect = _slow_chat
    return decider, service


async def _drain_until(
    gen: Any, predicate: Callable[[dict], bool], limit: int = 80
) -> dict:
    """从 SSE 生成器里取事件直到 ``predicate`` 命中。"""
    for _ in range(limit):
        event = await gen.__anext__()
        if predicate(event):
            return event
    raise AssertionError("没等到预期事件")


def _make_run(client, auth_header, team_id: int, enable_hil: bool = False) -> int:
    resp = client.post(
        f"/api/v1/agent-teams/{team_id}/runs",
        json={"message": "hello", "enable_hil": enable_hil},
        headers=auth_header,
    )
    assert resp.status_code == 201, resp.text
    return int(resp.json()["data"]["id"])


def _run_row(run_id: int):
    """重新读一条 run 行(新 session,避免读到 identity map 里的旧值)。"""
    from lumen_core.database import SessionLocal
    from lumen_models.agent_team_run import AgentRun

    db = SessionLocal()
    try:
        run = db.query(AgentRun).filter(AgentRun.id == run_id).first()
        if run is None:
            return None
        return {
            "status": run.status,
            "final_answer": run.final_answer,
            "error_message": run.error_message,
            "latency_ms": run.latency_ms,
        }
    finally:
        db.close()


def _wait_for_status(run_id: int, statuses: List[str], timeout: float = 30.0):
    """轮询直到 run 落到目标状态之一(返回最终状态)。"""
    deadline = time.monotonic() + timeout
    last = None
    while time.monotonic() < deadline:
        row = _run_row(run_id)
        if row is not None:
            last = row["status"]
            if last in statuses:
                return last
        time.sleep(0.1)
    raise AssertionError(
        f"run {run_id} 在 {timeout}s 内没到 {statuses},当前状态:{last}"
    )


# ---------------------------------------------------------------------------
# 阻断-2:SSE 客户端断线
# ---------------------------------------------------------------------------

def test_客户端断线后run仍落终态且锁不提前释放(
    client, auth_header, team_setup, tmp_user
):
    """回归(阻断-2):SSE 断线后 run 不能永远停在 running。

    之前终态是**主线程**收到 final 事件之后写的 —— 客户端一断,主线程
    的 async generator 被关闭,终态就永远写不进去,run 永远停在
    running(详情页一直转圈,只有 reaper 兜底能把它标成 failed)。

    现在终态由**后台图线程**落(跟图的执行绑定,与 SSE 连不连得上无关),
    同时执行锁也**跟着图走** —— 断线不会把锁提前放掉。

    断点选在 ``run_worker`` 节点开始之后:这时图线程已经在跑,而且
    正卡在 worker 的 sleep 里,锁必然还被持有。
    """
    from lumen_services.agents.runner import _RUN_LOCKS, TeamRunner

    decider, service = _slow_llm([team_setup["member"].id], delay=3.0)
    try:
        run_id = _make_run(
            client, auth_header, team_setup["team"].id, enable_hil=False
        )

        async def _disconnect() -> None:
            from lumen_core.database import SessionLocal

            db = SessionLocal()
            try:
                runner = TeamRunner(db, tmp_user.tenant_id, tmp_user.id)
                gen = runner.stream(run_id)
                # 一直取到 run_worker 开始 —— 后台线程已经在跑图了
                await _drain_until(
                    gen,
                    lambda e: (
                        e["event"] == "node_start"
                        and e["data"].get("step") == "run_worker"
                    ),
                )
                # **模拟客户端断线**:关掉 SSE 生成器
                await gen.aclose()
                # 断线后锁必须**还被后台线程持有** —— 提前放掉的话,
                # 第二个订阅者能并发启动第二张图。
                entry = _RUN_LOCKS.get(run_id)
                assert entry is not None, "锁表条目不该在图跑完前消失"
                assert entry[0].locked(), "断线后执行锁被提前放掉了"
            finally:
                db.close()

        asyncio.run(_disconnect())

        # 后台线程把图跑完 → 终态落库(哪怕客户端早就断了)
        status = _wait_for_status(run_id, ["completed", "failed"])
        assert status == "completed", _run_row(run_id)

        row = _run_row(run_id)
        assert row["final_answer"]
        assert row["latency_ms"] > 0

        # 锁最终要还回去(引用计数归零 → 锁表条目回收)
        deadline = time.monotonic() + 10
        while time.monotonic() < deadline and run_id in _RUN_LOCKS:
            time.sleep(0.1)
        assert run_id not in _RUN_LOCKS, "图跑完后锁表条目没回收"
    finally:
        decider.stop()
        service.stop()


def test_断线后不会跑第二遍图(client, auth_header, team_setup, tmp_user):
    """回归(阻断-2):断线之后**不能**有第二个执行流接着跑同一张图。

    断线瞬间锁如果被放掉,第二个订阅者会立刻启动第二张图 —— 同一个
    ``thread_id`` 上两个图并发写 checkpoint,还会写两条一模一样的
    assistant message。
    """
    from lumen_core.database import SessionLocal
    from lumen_models.chat import Message
    from lumen_services.agents.runner import TeamRunner

    decider, service = _slow_llm([team_setup["member"].id], delay=3.0)
    try:
        run_id = _make_run(
            client, auth_header, team_setup["team"].id, enable_hil=False
        )

        async def _disconnect_then_retry() -> None:
            from lumen_core.database import SessionLocal as _SL

            db = _SL()
            try:
                runner = TeamRunner(db, tmp_user.tenant_id, tmp_user.id)
                gen = runner.stream(run_id)
                await _drain_until(
                    gen,
                    lambda e: (
                        e["event"] == "node_start"
                        and e["data"].get("step") == "run_worker"
                    ),
                )
                await gen.aclose()

                # 断线后立刻再订阅一次 —— 它应该**等**第一张图跑完
                # (而不是并发跑第二张图)。
                gen2 = runner.stream(run_id)
                events = []
                try:
                    async for event in gen2:
                        events.append(event)
                except Exception as exc:  # noqa: BLE001
                    # 等锁超时 → RunBusyError 也算「没有并发跑第二张图」
                    assert "正在执行中" in str(exc), exc
                else:
                    names = [e["event"] for e in events]
                    # 第二个流只应看到终态回放,不能再看到节点执行
                    assert "node_start" not in names, names
            finally:
                db.close()

        asyncio.run(_disconnect_then_retry())

        status = _wait_for_status(run_id, ["completed", "failed"])
        assert status == "completed", _run_row(run_id)

        db = SessionLocal()
        try:
            msgs = db.query(Message).filter(Message.run_id == run_id).all()
            roles = sorted(m.role for m in msgs)
            # 只有一条 user + 一条 assistant —— 没跑第二遍
            assert roles == ["assistant", "user"], roles
        finally:
            db.close()
    finally:
        decider.stop()
        service.stop()


# ---------------------------------------------------------------------------
# 高-3:等锁超时
# ---------------------------------------------------------------------------

def test_第二个订阅者等锁超时抛RunBusyError(
    client, auth_header, team_setup, tmp_user, monkeypatch
):
    """高-3:第二个订阅者不能无限等锁 —— 超时抛 ``RunBusyError``。

    之前是 ``await asyncio.to_thread(lock.acquire)``:``to_thread``
    **取消不掉** —— 请求被取消 / 客户端断线时,那个线程仍然阻塞在
    ``acquire()`` 上;等锁被放出来它就把锁拿走了,而调用方早就不在了
    → **锁被永久占住**,这个 run 再也跑不了。

    现在改成非阻塞试拿 + 轮询,超时干净放弃(只回收引用,不碰别人
    的锁),并抛 409 语义的 ``RunBusyError``。
    """
    from lumen_core.config import settings
    from lumen_services.agents.runner import RunBusyError, TeamRunner

    monkeypatch.setattr(settings, "AGENT_TEAM_RUN_LOCK_TIMEOUT", 1)
    decider, service = _slow_llm([team_setup["member"].id], delay=5.0)
    try:
        run_id = _make_run(
            client, auth_header, team_setup["team"].id, enable_hil=False
        )

        async def _two_subscribers() -> None:
            from lumen_core.database import SessionLocal

            db = SessionLocal()
            try:
                runner = TeamRunner(db, tmp_user.tenant_id, tmp_user.id)
                gen1 = runner.stream(run_id)
                # 第一个订阅者拿到锁
                await gen1.__anext__()

                # 第二个订阅者:等 1 秒拿不到锁 → RunBusyError
                with pytest.raises(RunBusyError) as excinfo:
                    async for _ in runner.stream(run_id):
                        pass
                assert "正在执行中" in str(excinfo.value)

                await gen1.aclose()
            finally:
                db.close()

        # 加个超时护栏:旧实现是 ``asyncio.to_thread(lock.acquire)``,
        # 那个线程**取消不掉** —— 没有护栏的话这里是挂死而不是失败。
        async def _main() -> None:
            await asyncio.wait_for(_two_subscribers(), timeout=30)

        asyncio.run(_main())

        # 第一个订阅者的后台线程还在跑 —— 等它跑完,否则 fixture 清理
        # 会把 run 行删掉,而后台线程随后还要往 messages 里写这个
        # run_id → FK 1452。
        _wait_for_status(run_id, ["completed", "failed"], timeout=30)
    finally:
        decider.stop()
        service.stop()


# ---------------------------------------------------------------------------
# 高-1:进度心跳(reaper 的地基)
# ---------------------------------------------------------------------------

def test_run执行期间会发心跳(
    client, auth_header, team_setup, tmp_user
):
    """图在跑的时候必须发心跳 —— 这是 reaper 的地基。

    兜底 reaper 靠 ``updated_at`` 判断"这条 run 还有没有人管":进程死了
    就没人再心跳,reaper 才能把它收敛成 failed。反过来,心跳不推进的话,
    **正在跑的 run 会被 reaper 误杀**。

    这里断言的是"worker 线程在图跑的时候调过 ``touch_run``"——不看
    时间戳,因为**终态落库本身也会 bump ``updated_at``**,直接比时间戳
    分不清是心跳还是收尾。
    (``touch_run`` 确实会推进时间戳这件事由
    ``tests/unit/test_run_reaper.py`` 负责。)
    """
    from lumen_core.database import SessionLocal
    from lumen_services.agents import runner as runner_mod
    from lumen_services.agents.runner import TeamRunner

    calls: List[int] = []
    real_touch = runner_mod.touch_run

    def _spy(run_id: int) -> bool:
        calls.append(run_id)
        return real_touch(run_id)

    decider, service = _slow_llm([team_setup["member"].id], delay=3.0)
    try:
        run_id = _make_run(
            client, auth_header, team_setup["team"].id, enable_hil=False
        )

        db = SessionLocal()
        try:
            async def _run_until_worker() -> None:
                runner = TeamRunner(db, tmp_user.tenant_id, tmp_user.id)
                gen = runner.stream(run_id)
                await _drain_until(
                    gen,
                    lambda e: (
                        e["event"] == "node_start"
                        and e["data"].get("step") == "run_worker"
                    ),
                )
                await gen.aclose()

            with patch.object(runner_mod, "touch_run", _spy):
                asyncio.run(_run_until_worker())

            assert run_id in calls, (
                "图在跑但没发心跳 —— reaper 会把正在跑的 run 误判成卡死"
            )
        finally:
            db.close()

        _wait_for_status(run_id, ["completed", "failed"])
    finally:
        decider.stop()
        service.stop()


# ---------------------------------------------------------------------------
# 高-2 / 中-7:SSE 端点的预检(状态码要在建流之前定下来)
# ---------------------------------------------------------------------------

def test_stream_run不存在返404而不是200加error帧(
    client, auth_header, team_setup
):
    """中-7:SSE 端点必须**先**判 run 存不存在。

    之前 run 不存在时,端点照样返回 200 + 一个 ``error`` 事件帧 ——
    前端拿到 200 就当"流建立成功",只能去解析流里的 error 帧才知道
    出事了。HTTP 状态码这时已经改不了了。
    """
    resp = client.get(
        f"/api/v1/agent-teams/{team_setup['team'].id}/runs/999999999/stream",
        headers=auth_header,
    )
    assert resp.status_code == 404, resp.text


def test_stream_跨团队run返404(client, auth_header, team_setup):
    """中-7:跨团队的 run → 404(IDOR 一律 404,不泄露存在性)。"""
    run_id = _make_run(
        client, auth_header, team_setup["team"].id, enable_hil=False
    )
    resp = client.get(
        f"/api/v1/agent-teams/{team_setup['team'].id + 99999}"
        f"/runs/{run_id}/stream",
        headers=auth_header,
    )
    assert resp.status_code == 404, resp.text


def test_stream_PG不可用返503(client, auth_header, team_setup):
    """高-2:PG(checkpointer)连不上 → 503,不是 500。

    之前 ``CheckpointerService.get()`` 建连接池用的是 ``open=None``
    (后台建连接,不报错),``PostgresSaver.__init__`` 也不连库 —— PG 真
    挂了照样返回一个"看起来正常"的 saver,直到第一次真查询才炸
    ``psycopg.OperationalError``。那个异常不是 ``TeamRunError``
    → 冒到 FastAPI 就是 500。

    现在端点在建流之前做一次真的 ``SELECT 1`` 往返,不通就 503。
    """
    from lumen_core.checkpointer import CheckpointerService

    run_id = _make_run(
        client, auth_header, team_setup["team"].id, enable_hil=False
    )
    with patch.object(CheckpointerService, "health", return_value=False):
        resp = client.get(
            f"/api/v1/agent-teams/{team_setup['team'].id}"
            f"/runs/{run_id}/stream",
            headers=auth_header,
        )
    assert resp.status_code == 503, resp.text
    assert resp.status_code != 500, resp.text


def test_stream_checkpointer未启用返503(
    client, auth_header, team_setup, monkeypatch
):
    """高-2:``LANGGRAPH_CHECKPOINT_ENABLED=false`` → 503(fail closed)。

    run 要在**关掉开关之前**建好 —— POST /runs 现在自己也会做
    checkpointer 预检(中-4),开关关着的时候 POST 直接 503,建不出 run。
    """
    from lumen_core.config import settings

    run_id = _make_run(
        client, auth_header, team_setup["team"].id, enable_hil=False
    )
    monkeypatch.setattr(settings, "LANGGRAPH_CHECKPOINT_ENABLED", False)
    resp = client.get(
        f"/api/v1/agent-teams/{team_setup['team'].id}/runs/{run_id}/stream",
        headers=auth_header,
    )
    assert resp.status_code == 503, resp.text


def test_post_runs_checkpointer未启用返503(
    client, auth_header, team_setup, monkeypatch
):
    """中-4:checkpointer 不可用时 POST /runs 也要 503。

    建 run 之前不探 PG 的话,PG 挂了照样 201 —— 留下一条永远
    ``running`` 的僵尸 run(checkpoint 写不进去,run 也不会推进)。
    """
    from lumen_core.config import settings

    monkeypatch.setattr(settings, "LANGGRAPH_CHECKPOINT_ENABLED", False)
    resp = client.post(
        f"/api/v1/agent-teams/{team_setup['team'].id}/runs",
        json={"message": "hello", "enable_hil": False},
        headers=auth_header,
    )
    assert resp.status_code == 503, resp.text
    assert resp.status_code != 500, resp.text


def test_stream_run正在执行返409(client, auth_header, team_setup):
    """中-7:同一个 run 正被别的订阅者执行 → 409(别进去干等)。"""
    from lumen_services.agents.runner import _acquire_run_lock_handle

    run_id = _make_run(
        client, auth_header, team_setup["team"].id, enable_hil=False
    )
    # 假装另一个订阅者正拿着执行锁
    handle = _acquire_run_lock_handle(run_id)
    assert handle.try_acquire() is True
    try:
        resp = client.get(
            f"/api/v1/agent-teams/{team_setup['team'].id}"
            f"/runs/{run_id}/stream",
            headers=auth_header,
        )
    finally:
        handle.release()

    assert resp.status_code == 409, resp.text


# ---------------------------------------------------------------------------
# 高-4:并发 resume
# ---------------------------------------------------------------------------

def test_并发resume只有一个成功另一个409(
    client, auth_header, team_setup
):
    """高-4:两个并发 ``POST /resume`` 不能都基于同一份旧状态写决策。

    之前是「读-改-写」:两个请求都读到 ``status=awaiting_plan``,都会
    写 decision(后写的覆盖先写的),而且两个都把 status 改回 running
    —— 后续会有**两个** stream 订阅者各自启动第二张图。

    现在用 ``SELECT ... FOR UPDATE`` 把两个事务串起来:第二个等到
    第一个提交后才读,读到的是 running → 409(fail closed)。

    **测试怎么保证两个请求真的撞上**:patch 掉 ``get_run``,在**读完
    之后**卡 1 秒 —— 逼两个请求都基于同一份旧状态往下走。没有这个
    延迟的话,两个请求很容易天然错开(一个提交完另一个才读),旧代码
    也能"碰巧"通过,测不出东西。
    """
    from lumen_main import app
    from lumen_services.agents.runner import TeamRunner

    decider, service = _slow_llm([team_setup["member"].id], delay=0.0)
    original_get_run = TeamRunner.get_run

    def _slow_get_run(self, run_id, team_id=None, for_update=False):
        run = original_get_run(self, run_id, team_id, for_update)
        # 读完再卡一会儿 —— 两个请求都读到旧状态
        time.sleep(1.0)
        return run

    try:
        run_id = _make_run(
            client, auth_header, team_setup["team"].id, enable_hil=True
        )
        # 先跑到 HiTL 中断点 → awaiting_plan
        resp = client.get(
            f"/api/v1/agent-teams/{team_setup['team'].id}/runs/{run_id}/stream",
            headers=auth_header,
        )
        assert resp.status_code == 200, resp.text
        assert _run_row(run_id)["status"] == "awaiting_plan"

        barrier = threading.Barrier(2)
        results: List[int] = []
        lock = threading.Lock()

        with patch.object(TeamRunner, "get_run", _slow_get_run):
            def _resume() -> None:
                local_client = TestClient(app)
                barrier.wait()
                r = local_client.post(
                    f"/api/v1/agent-teams/{team_setup['team'].id}/runs/"
                    f"{run_id}/resume",
                    json={"action": "approve"},
                    headers=auth_header,
                )
                with lock:
                    results.append(r.status_code)

            threads = [threading.Thread(target=_resume) for _ in range(2)]
            for t in threads:
                t.start()
            for t in threads:
                t.join(timeout=30)

        assert len(results) == 2, results
        assert sorted(results) == [200, 409], (
            f"应该一个成功一个 409,实际:{results}"
        )

        # 决策只写了一份,status 只被放行一次
        from lumen_core.database import SessionLocal
        from lumen_models.agent_team_run import AgentRun

        db = SessionLocal()
        try:
            run = db.query(AgentRun).filter(AgentRun.id == run_id).first()
            assert run.status == "running"
            decision = (run.interrupt_payload or {}).get("decision")
            assert decision is not None
            assert decision["action"] == "approve"
        finally:
            db.close()
    finally:
        decider.stop()
        service.stop()
