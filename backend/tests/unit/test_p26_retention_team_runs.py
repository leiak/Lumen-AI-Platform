"""P2-6 retention tests — 团队 run 表 + PG checkpoint 的保留策略。

覆盖:

- ``agent_team_runs`` 走 **30 / 90 天**窗口(跟单 agent 的 ``agent_runs``
  一致,D2 决策:运行记录保留完整 30 天,超期先归档、90 天后硬删);
- 硬删前**解引用**:``messages.run_id`` / ``conversations.last_run_id``
  置 NULL,子行本身保留 —— 不撞 MySQL 1451,也不误删用户可见的对话内容;
- ``dry_run_count`` 返回团队 run 的 key(跟清扫名单同步,不再各写一份);
- ``list_runs`` 默认过滤已归档的 run;
- PG checkpoint 清扫:白名单取补集 + fail closed。

D2 决策见 docs-internal/roadmap/2026-12-12-agent-upgrade-direction.md。
"""
import os
import sys
import uuid
from datetime import datetime, timedelta

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(__file__))))

from sqlalchemy import text as sa_text

from lumen_models.agent import Agent  # noqa: F401
from lumen_models.agent_team import AgentTeam  # noqa: F401
from lumen_models.agent_team_run import AgentRun, AgentRunStatus
from lumen_models.chat import Conversation, Message  # noqa: F401
from lumen_models.external_app import ExternalApp, ExternalVisitor  # noqa: F401
from lumen_models.knowledge import KnowledgeBase  # noqa: F401
from lumen_models.model_config import ModelConfig  # noqa: F401
from lumen_models.tenant import Tenant  # noqa: F401
from lumen_models.user import User  # noqa: F401
from lumen_models.workflow import Workflow, WorkflowRun  # noqa: F401

from lumen_core.database import (
    SessionLocal,
    engine,
    ensure_agent_team_runs_archived_at,
)
from lumen_services.retention import (
    _SWEEP_TABLES,
    _TABLE_WINDOWS,
    archive_old_logs,
    dry_run_count,
)


@pytest.fixture(autouse=True, scope="module")
def _ensure_archived_at_column():
    """retention 的软删扫描依赖 ``archived_at`` 列 —— 先保证它在。"""
    ensure_agent_team_runs_archived_at()


@pytest.fixture
def team_setup(tmp_user):
    """建一个 team + 一个 conversation,供 run 挂靠。"""
    from lumen_models.agent_team import AgentTeamMember

    db = SessionLocal()
    suffix = uuid.uuid4().hex[:8]
    manager = Agent(
        name=f"p26-mgr-{suffix}", description="manager",
        prompt_template="You manage.", model_name="qwen2.5:0.5b",
        tenant_id=1, is_active=True,
    )
    db.add(manager)
    db.commit()
    db.refresh(manager)

    team = AgentTeam(
        name=f"p26-team-{suffix}", description="p26 retention test team",
        manager_agent_id=manager.id, tenant_id=1, is_active=True,
        route_policy="manager_decides",
    )
    db.add(team)
    db.commit()
    db.refresh(team)

    member = AgentTeamMember(
        team_id=team.id, agent_id=manager.id, role="a", is_active=True,
    )
    db.add(member)
    db.commit()
    db.refresh(member)

    conv = Conversation(
        title=f"p26-conv-{suffix}", user_id=tmp_user.id, tenant_id=1,
        team_id=team.id,
    )
    db.add(conv)
    db.commit()
    db.refresh(conv)

    # 先把 id 抓成普通 int —— session 关掉之后再访问 ORM 对象的属性会
    # 抛 DetachedInstanceError(teardown 里正是这个坑)。
    ids = {"team_id": team.id, "manager_id": manager.id, "conv_id": conv.id}

    yield {
        "team_id": ids["team_id"],
        "manager_id": ids["manager_id"],
        "conv_id": ids["conv_id"],
        "user_id": tmp_user.id,
    }
    db.close()
    _cleanup(ids["team_id"], ids["manager_id"], ids["conv_id"])


def _cleanup(team_id: int, agent_id: int, conv_id: int) -> None:
    """按 FK 顺序删干净测试数据。

    顺序被 FK 环逼出来(``conversations.last_run_id`` ↔
    ``agent_team_runs``):消息 → 解引用 last_run_id → run → conversation
    → member → team → agent。异常**不吞** —— 清理失败意味着测试把垃圾
    写进了 dev DB,必须让测试红掉。
    """
    db = SessionLocal()
    try:
        db.query(Message).filter(Message.conversation_id == conv_id).delete(
            synchronize_session=False
        )
        db.query(Conversation).filter(Conversation.id == conv_id).update(
            {Conversation.last_run_id: None}, synchronize_session=False
        )
        db.query(AgentRun).filter(AgentRun.conversation_id == conv_id).delete(
            synchronize_session=False
        )
        db.query(Conversation).filter(Conversation.id == conv_id).delete(
            synchronize_session=False
        )
        from lumen_models.agent_team import AgentTeamMember

        db.query(AgentTeamMember).filter(AgentTeamMember.team_id == team_id).delete(
            synchronize_session=False
        )
        db.query(AgentTeam).filter(AgentTeam.id == team_id).delete(
            synchronize_session=False
        )
        db.query(Agent).filter(Agent.id == agent_id).delete(
            synchronize_session=False
        )
        db.commit()
    finally:
        db.close()


def _make_run(
    conv_id: int,
    team_id: int,
    user_id: int,
    *,
    age_days: int,
    marker: str,
) -> int:
    """建一条团队 run,并把 ``created_at`` 回拨 ``age_days`` 天。"""
    db = SessionLocal()
    try:
        run = AgentRun(
            team_id=team_id,
            conversation_id=conv_id,
            user_id=user_id,
            tenant_id=1,
            thread_id=f"p26-{marker}",
            checkpoint_ns="",
            status=AgentRunStatus.COMPLETED,
            final_answer="done",
        )
        db.add(run)
        db.commit()
        db.refresh(run)
        run_id = run.id
    finally:
        db.close()

    past = datetime.utcnow() - timedelta(days=age_days)
    with engine.begin() as conn:
        conn.execute(
            sa_text("UPDATE agent_team_runs SET created_at = :ts WHERE id = :id"),
            {"ts": past, "id": run_id},
        )
    return run_id


def _fetch_fresh(model_class, row_id: int):
    """用新 session 取一行(绕开 identity map 的旧快照)。"""
    db = SessionLocal()
    try:
        return db.get(model_class, row_id)
    finally:
        db.close()


# ---------------------------------------------------------------------------
# 窗口配置
# ---------------------------------------------------------------------------

def test_agent_team_runs_uses_30_90_window():
    """团队 run 表必须走 30 / 90 天窗口,不能落回默认的 90 / 180。

    D2 决策:运行记录保留完整 30 天。落回 180 天的话,run 明细会
    在库里堆三个月。
    """
    assert _TABLE_WINDOWS.get("agent_team_runs") == (30, 90)
    assert ("agent_team_runs", "agent_team_runs") in _SWEEP_TABLES


def test_dry_run_count_includes_agent_team_runs_keys():
    """dry_run 的返回 key 必须跟着清扫名单走。

    之前这里是手写的 dict —— ``_SWEEP_TABLES`` 涨了表,dict 没跟着涨,
    结果就是新表被扫了但计数不出现(静默漏报)。现在两边都从
    ``_SWEEP_TABLES`` 派生。
    """
    counts = dry_run_count(days_soft=90, days_hard=180)
    assert "would_soft_delete_agent_team_runs" in counts
    assert "would_hard_delete_agent_team_runs" in counts


# ---------------------------------------------------------------------------
# 软删 / 硬删
# ---------------------------------------------------------------------------

def test_team_run_soft_deleted_after_30_days(team_setup):
    """40 天的 run(>= 30 天,< 90 天)被打上 archived_at,但行还在。"""
    team_id = team_setup["team_id"]
    conv_id = team_setup["conv_id"]
    user_id = team_setup["user_id"]

    run_id = _make_run(
        conv_id, team_id, user_id, age_days=40, marker=uuid.uuid4().hex[:8],
    )
    result = archive_old_logs(days_soft=90, days_hard=180, batch_size=100)
    assert result["soft_deleted_agent_team_runs"] >= 1

    row = _fetch_fresh(AgentRun, run_id)
    assert row is not None, "40 天的 run 不该被硬删(窗口是 30/90)"
    assert row.archived_at is not None


def test_team_run_hard_deleted_after_90_days(team_setup):
    """100 天的 run 被硬删。"""
    team_id = team_setup["team_id"]
    conv_id = team_setup["conv_id"]
    user_id = team_setup["user_id"]

    run_id = _make_run(
        conv_id, team_id, user_id, age_days=100, marker=uuid.uuid4().hex[:8],
    )
    result = archive_old_logs(days_soft=90, days_hard=180, batch_size=100)
    assert result["hard_deleted_agent_team_runs"] >= 1
    assert _fetch_fresh(AgentRun, run_id) is None


def test_hard_delete_unlinks_children_instead_of_1451(team_setup):
    """硬删 run 之前先解引用 —— 子行留下,FK 引用清掉。

    ``agent_team_runs`` 被两个表反向 FK 指着:
    ``conversations.last_run_id``(conversations_ibfk_3)与
    ``messages.run_id``(messages_ibfk_2)。不先置 NULL 就 DELETE,
    MySQL 直接 1451 报错,整批清扫全崩。

    语义选择:**置 NULL 而不是连带删**。消息与会话是用户可见的对话内容,
    必须留下;丢的只是"这条消息属于哪一次 run"这层引用。
    """
    team_id = team_setup["team_id"]
    conv_id = team_setup["conv_id"]
    user_id = team_setup["user_id"]

    run_id = _make_run(
        conv_id, team_id, user_id, age_days=100, marker=uuid.uuid4().hex[:8],
    )
    db = SessionLocal()
    try:
        msg = Message(
            conversation_id=conv_id, role="assistant",
            content="hello from run", run_id=run_id,
        )
        db.add(msg)
        db.commit()
        db.refresh(msg)
        msg_id = msg.id

        db.query(Conversation).filter(Conversation.id == conv_id).update(
            {Conversation.last_run_id: run_id}, synchronize_session=False
        )
        db.commit()
    finally:
        db.close()

    archive_old_logs(days_soft=90, days_hard=180, batch_size=100)

    # run 没了
    assert _fetch_fresh(AgentRun, run_id) is None

    # 消息还在,但引用被解掉
    row = _fetch_fresh(Message, msg_id)
    assert row is not None, "消息不该被连带删除"
    assert row.run_id is None

    # 会话还在,last_run_id 也被解掉
    conv_row = _fetch_fresh(Conversation, conv_id)
    assert conv_row is not None, "会话不该被连带删除"
    assert conv_row.last_run_id is None


# ---------------------------------------------------------------------------
# 查询侧
# ---------------------------------------------------------------------------

def test_list_runs_excludes_archived(team_setup):
    """已归档的 run 不进默认列表。"""
    from lumen_services.agents.runner import TeamRunner

    team_id = team_setup["team_id"]
    conv_id = team_setup["conv_id"]
    user_id = team_setup["user_id"]

    live_id = _make_run(
        conv_id, team_id, user_id, age_days=1, marker=uuid.uuid4().hex[:8],
    )
    archived_id = _make_run(
        conv_id, team_id, user_id, age_days=40, marker=uuid.uuid4().hex[:8],
    )
    archive_old_logs(days_soft=90, days_hard=180, batch_size=100)

    db = SessionLocal()
    try:
        runner = TeamRunner(db, tenant_id=1, user_id=user_id)
        rows, _total = runner.list_runs(team_id=team_id)
        ids = [r.id for r in rows]
        assert live_id in ids
        assert archived_id not in ids, "已归档的 run 不该出现在默认列表里"

        # 显式 include_archived 时归档数据要能捞回来(审计 / 历史回看)。
        rows_all, _total = runner.list_runs(
            team_id=team_id, include_archived=True,
        )
        assert archived_id in [r.id for r in rows_all]
    finally:
        db.close()


def test_live_thread_ids_contains_run_thread(team_setup):
    """PG 清扫的白名单必须真的从 MySQL 里读到 run 的 thread_id。

    这条是 PG 清扫判据的地基:白名单取自 ``agent_team_runs.thread_id``,
    读不到就等于把 PG 里的 checkpoint 全当孤儿。
    """
    from lumen_services.checkpoint_retention import live_thread_ids

    team_id = team_setup["team_id"]
    conv_id = team_setup["conv_id"]
    user_id = team_setup["user_id"]
    marker = uuid.uuid4().hex[:8]
    _make_run(conv_id, team_id, user_id, age_days=1, marker=marker)

    live = live_thread_ids()
    assert f"p26-{marker}" in live
