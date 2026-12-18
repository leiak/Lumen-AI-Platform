# -*- coding: utf-8 -*-
"""AgentRun 终态清理 ``interrupt_payload`` 的单元测试(P2-5 复核 中-5)。

**语义统一为"decision 只在 awaiting 期间有值"**。

run 一旦离开 awaiting(跑完 / 失败 / 被拒绝),``interrupt_payload`` 里
的 plan / proposed_workers / decision 就是**过期**的 —— 前端拿到非空的
``interrupt_payload`` 就渲染审批面板
(``frontend/components/agent-team/TeamRunsPanel.tsx`` 的
``handleSelectRun``),一个已经跑完的 run 不该再显示"等你审批"。

这里只测纯内存的状态迁移(``_apply_completion`` /
``lumen_services.agents.run_cleanup.clear_interrupt_payload``),
不碰 DB、不碰图;端到端的行为(跑完 / 失败两条路径)在
``tests/integration/test_agent_team_runs.py`` 里覆盖。
"""
from lumen_models.agent_team_run import AgentRun, AgentRunStatus
from lumen_services.agents.run_cleanup import clear_interrupt_payload
from lumen_services.agents.runner import TeamRunner


def _runner() -> TeamRunner:
    """造一个只用来改内存对象的 runner(这几个方法不碰 DB)。"""
    return TeamRunner(db=None, tenant_id=1, user_id=1)  # type: ignore[arg-type]


def _run(**kwargs) -> AgentRun:
    """一条**瞬态**(没落库)的 run 行。"""
    base = {
        "id": 1,
        "team_id": 1,
        "conversation_id": 1,
        "user_id": 1,
        "tenant_id": 1,
        "status": AgentRunStatus.AWAITING_PLAN,
        "thread_id": "team-1-conv-1-run-1",
        "checkpoint_ns": "",
    }
    base.update(kwargs)
    return AgentRun(**base)


def test_apply_completion_清掉interrupt_payload():
    """跑完 → ``interrupt_payload`` 必须是 None(不该再显示审批面板)。"""
    runner = _runner()
    run = _run(
        interrupt_payload={
            "phase": "plan",
            "proposed_workers": [7, 8],
            "decision": {"action": "approve"},
        },
        msg_metadata={"request": {"user_message": "hi"}},
    )

    runner._apply_completion(run, {"final_answer": "done"})

    assert run.status == AgentRunStatus.COMPLETED
    assert run.interrupt_payload is None, (
        f"跑完的 run 不该还挂着 interrupt_payload: {run.interrupt_payload}"
    )
    # decision 不丢 —— 挪进 msg_metadata 存档(审计要用)。
    assert run.msg_metadata["decision"] == {"action": "approve"}
    # 原来的 metadata 不能被覆盖掉。
    assert run.msg_metadata["request"]["user_message"] == "hi"


def test_clear_interrupt_没有decision时只清payload():
    """没有 decision 的 payload → 只清 payload,不动 msg_metadata。"""
    run = _run(
        interrupt_payload={"phase": "plan", "proposed_workers": [7]},
        msg_metadata={"request": {"user_message": "hi"}},
    )

    # 2026-12-18:清理逻辑搬到 ``lumen_services.agents.run_cleanup``
    # (runner 和兜底 reaper 共用),从 TeamRunner 的实例方法变成模块级函数。
    clear_interrupt_payload(run)

    assert run.interrupt_payload is None
    assert "decision" not in (run.msg_metadata or {})
    assert run.msg_metadata["request"]["user_message"] == "hi"


def test_apply_completion_awaiting_since被清空():
    """跑完 → ``awaiting_since_at`` 也得清(不再"等待审批中")。"""
    runner = _runner()
    run = _run(interrupt_payload={"phase": "plan"})

    runner._apply_completion(run, {"final_answer": "done"})

    assert run.awaiting_since_at is None
    assert run.final_answer == "done"
