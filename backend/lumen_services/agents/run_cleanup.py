"""run 终态清理 —— 清掉"审批面板残留"和"孤儿 user message"。

这两个清理动作有**两处**调用方,逻辑必须完全一致,所以抽到这个模块:

- :func:`clear_interrupt_payload` —— run 离开 ``awaiting_*`` 之后,清掉
  ``interrupt_payload``(``decision`` 挪进 ``msg_metadata`` 存档)。
  调用方:``TeamRunner`` 的完成 / 失败 / 拒绝路径,以及兜底 reaper。
- :func:`drop_orphan_user_message` —— 删掉"没有回答"的那条 user
  message(失败时在会话里留下半个轮次)。
  调用方:``TeamRunner._mark_failed_by_id``,以及兜底 reaper。

**为什么单独一个模块**:``runner`` 在模块级 import ``run_reaper``
(心跳 ``touch_run``),而 ``run_reaper`` 需要这两个清理函数 —— 放一起会
形成循环 import。独立模块两边都能安全 import。

**为什么 reaper 也要清**:reaper 收的是"进程死了、run 卡在 running"的
行。这种 run 可能是**刚 resume 完就死了**的 —— 那会儿
``interrupt_payload`` 里还带着 decision(图还没来得及消费)。reaper 只
把它改成 ``failed``,decision 就留在那儿了,前端拿到非空的
``interrupt_payload`` 照样渲染审批面板 —— 一个已经失败的 run 让人
"再批一次"。孤儿 user message 同理。
"""
from __future__ import annotations

import logging
from typing import Any, Dict

from sqlalchemy.orm import Session

from lumen_models.agent_team_run import AgentRun

logger = logging.getLogger(__name__)


def clear_interrupt_payload(run: AgentRun) -> None:
    """把 ``interrupt_payload`` 清掉,``decision`` 挪进 ``msg_metadata`` 存档。

    **语义统一为"decision 只在 awaiting 期间有值"**。run 一旦离开
    awaiting(跑完 / 失败 / 被拒绝),``interrupt_payload`` 里的
    plan / proposed_workers / worker_outputs / decision 就是**过期**
    的 —— 前端拿到非空的 ``interrupt_payload`` 就渲染审批面板
    (``TeamRunsPanel.handleSelectRun``),一个已经跑完(或者已经失败)的
    run 不该再显示"等你审批"。

    decision 本身挪进 ``msg_metadata["decision"]`` 存档 —— 审计
    需要知道"用户批准/拒绝了什么",但它不属于"当前还等着审批"这
    个语义。

    **注意别在 resume(approve / modify)之后清**:那会儿图还没
    消费决策 —— ``state_graph.plan_review`` 是从
    ``AgentRun.interrupt_payload['decision']`` 把决策读回来的。

    本函数**不 commit** —— 跟状态更新放在同一个事务里(要么都成,
    要么都回滚)。
    """
    payload = run.interrupt_payload or {}
    decision = payload.get("decision")
    if decision:
        metadata: Dict[str, Any] = dict(run.msg_metadata or {})
        metadata["decision"] = decision
        run.msg_metadata = metadata
    run.interrupt_payload = None


def drop_orphan_user_message(db: Session, run_id: int) -> None:
    """删掉"没有回答"的那条 user message(中-8)。

    **为什么会有孤儿**:``load_context`` 在图的**开头**就 commit 了
    user message,``persist`` 在图的**末尾**才 commit assistant
    message —— 两次独立的事务。中间任何一步失败(LLM 挂了 /
    persist 写失败 / 连接断了),就会留下一条**没有回答的 user
    message**:会话列表里多出半截轮次,用户看着像"消息发出去了但
    没人理"。

    失败是终态 → 把那条孤儿 user message 一起清掉,让"失败"在数据
    上是干净的(没有半个轮次)。**用户输入没丢** —— 它在
    ``AgentRun.msg_metadata["request"]["user_message"]`` 里,run
    记录还留着(带 error_message),排查 / 重试都拿得到。

    **只在没有 assistant message 时才删**:assistant 在了说明这一轮
    其实写完了(失败发生在更后面的收尾步骤,比如落终态时 DB 抖
    了一下),那不是孤儿。

    **不在 awaiting 状态时删**:HiTL 中断时图是"正常停在审批点",
    user message 单独存在是对的 —— 它正等着用户批。
    """
    from lumen_models.chat import Message

    try:
        has_assistant = (
            db.query(Message.id)
            .filter(
                Message.run_id == run_id,
                Message.role == "assistant",
            )
            .first()
        )
        if has_assistant is not None:
            return
        deleted = (
            db.query(Message)
            .filter(
                Message.run_id == run_id,
                Message.role == "user",
            )
            .delete(synchronize_session=False)
        )
        if deleted:
            logger.info(
                "dropped orphan user message of failed run %s "
                "(%s row(s))",
                run_id, deleted,
            )
    except Exception:  # noqa: BLE001
        # 清理失败不该把"标记失败"这条主流程也带崩 —— 孤儿 message
        # 只是脏数据,run 状态才是关键。
        logger.warning(
            "failed to drop orphan user message of run %s",
            run_id, exc_info=True,
        )
