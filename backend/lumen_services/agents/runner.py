"""TeamRunner — run-record facade over the LangGraph team graph (P2-5).

M39 引入 ``AgentRun`` 作为"一次团队对话执行"的主线实体;P2-5 把
LangGraph checkpointer 接上,让 run 支持 **跨进程 resume**(HiTL 审批
可以隔天再点)。本模块是这层能力的唯一入口:

    runner = TeamRunner(db, tenant_id, user_id)
    run = runner.start(team_id=..., message=...)      # 建 run 记录
    async for ev in runner.stream(run.id): ...        # 执行 + SSE 事件
    runner.resume(run.id, "approve", None)            # HiTL 决策

设计要点
--------

**run 记录先于图启动**。``agent_team_runs.conversation_id`` 是 NOT NULL,
所以 ``start()`` 必须先把对话 resolve 出来(``resolve_team_conversation``)
再建 run 行;图侧 ``load_context`` 拿到的 ``request_conversation_id`` 一定
指向同一条对话 —— 对话解析只有一份实现,两边共用。

**thread_id per-run**。M39 spec 写的是
``thread_id = f"team-{tid}-conv-{cid}"`` + ``checkpoint_ns = f"run-{rid}"``,
但 **LangGraph 1.2 对顶层图会把 checkpoint_ns 重置成 ""**
(``langgraph/pregel/_loop.py``)—— namespace 隔离在 1.2 实际不生效。
如果照 spec 实现,同一对话的多个 run 会共用一个 thread,checkpoint 互相
覆盖,resume 会读到别的 run 的 state。

所以本实现改成 **per-run thread_id**:
``team-{tid}-conv-{cid}-run-{rid}``,``checkpoint_ns`` 留空(与 LangGraph
1.2 的实际行为一致)。代价是"跨 run 的时间旅行"做不了 —— 但时间旅行
面板本来就是 per-run 的(checkpoints 端点挂在 run 下)。

**决策走 DB,不走 resume 值**。LangGraph 的静态中断(``interrupt_before``)
不会把 ``Command(resume=...)`` 的值交给节点 —— 被中断的节点只是**重新
执行一遍**。所以用户决策写到 ``AgentRun.interrupt_payload['decision']``,
由 ``state_graph.plan_review`` 读回来消费。

**不 fallback 到 in-memory**。checkpointer 是"跨进程 resume"这个契约的
核心,PG 挂了就是挂了(返回 503),不假装能跑。
"""
from __future__ import annotations

import asyncio
import json
import logging
import threading
import uuid
from datetime import datetime
from typing import Any, AsyncIterator, Dict, List, Optional, Tuple

from sqlalchemy.orm import Session

from lumen_core.checkpointer import CheckpointerService
from lumen_core.config import settings
from lumen_models.agent_team_run import AgentRun, AgentRunStatus
from lumen_schemas.agent_team_run import CheckpointSummary
from lumen_services.agents.state_graph import build_team_graph, node_summary
from lumen_services.agents.team import resolve_team_conversation

logger = logging.getLogger(__name__)


# 中断节点 → HiTL 阶段
_INTERRUPT_PHASE_BY_NODE = {
    "plan_review": "plan",
    "aggregate": "result",
}

# 图节点名集合 —— ``astream_events`` 会把每个节点包成一条 chain 事件,
# 只关心这些名字,其余(LangGraph 根 chain / langchain 内部节点)忽略。
_GRAPH_NODE_NAMES = frozenset(
    {
        "load_context",
        "decide_routing",
        "plan_review",
        "run_worker",
        "aggregate",
        "persist",
    }
)


# 每个 run 一把进程内锁:防止同一个 run 被并发执行两次(前端断线重连
# / 重复订阅 stream 时,第二个订阅会等第一个跑完,然后回放终态)。
#
# 用 ``threading.Lock`` 而不是 ``asyncio.Lock``:后者绑定 event loop,
# 而 TestClient 每个请求可能起新 loop —— 跨 loop 用会抛
# "is bound to a different event loop"。这里用 to_thread 拿锁,不阻塞
# 事件循环。
_RUN_LOCKS: Dict[int, Tuple[threading.Lock, int]] = {}
_RUN_LOCKS_GUARD = threading.Lock()


def _acquire_run_lock(run_id: int) -> threading.Lock:
    """取(必要时建)某个 run 的执行锁,并登记一次引用。

    **只登记,不阻塞** —— 真正的 ``lock.acquire()`` 由调用方在合适的
    线程里做(``stream()`` 用 ``asyncio.to_thread`` 拿,免得堵事件循环)。

    引用计数是为了让"最后一个使用者退出"时能把条目清掉 —— 锁表不能
    随 run 数无限增长。
    """
    with _RUN_LOCKS_GUARD:
        lock, count = _RUN_LOCKS.get(run_id, (None, 0))
        if lock is None:
            lock = threading.Lock()
        _RUN_LOCKS[run_id] = (lock, count + 1)
    return lock


def _release_run_lock(run_id: int, lock: threading.Lock) -> None:
    """回收一次引用(没有别的引用时把锁表条目删掉)。

    **不负责 release 锁本身** —— 加锁/解锁成对由调用方负责
    (``lock.acquire()`` / ``lock.release()``),这里只管引用计数。
    """
    with _RUN_LOCKS_GUARD:
        entry = _RUN_LOCKS.get(run_id)
        if entry is None or entry[0] is not lock:
            return
        count = entry[1] - 1
        if count <= 0:
            _RUN_LOCKS.pop(run_id, None)
        else:
            _RUN_LOCKS[run_id] = (lock, count)


class TeamRunError(Exception):
    """TeamRunner 的基类异常(facade 层,不带 HTTP 语义)。"""

    status_code = 400


class RunNotFoundError(TeamRunError):
    """run 不存在,或不属于当前租户 / 团队(IDOR 一律 404)。"""

    status_code = 404


class RunStateError(TeamRunError):
    """run 当前状态不允许该操作(如对已完成的 run 调 resume)。"""

    status_code = 409


class CheckpointUnavailableError(TeamRunError):
    """checkpointer 不可用(PG 没起 / 未启用)→ 503。"""

    status_code = 503


class TeamRunner:
    """M39 ``/runs`` 系列的 facade。

    构造一次、复用:``TeamRunner(db, tenant_id, user_id)``。
    所有查询都带 tenant 过滤,防止跨租户 IDOR。
    """

    def __init__(self, db: Session, tenant_id: int, user_id: int) -> None:
        self.db = db
        self.tenant_id = tenant_id
        self.user_id = user_id

    # ------------------------------------------------------------------
    # run 记录
    # ------------------------------------------------------------------
    def start(
        self,
        *,
        team_id: int,
        message: str,
        conversation_id: Optional[int] = None,
        route_policy: Optional[str] = None,
        member_ids: Optional[List[int]] = None,
        enable_hil: bool = True,
    ) -> AgentRun:
        """建一条 run 记录(status=running),**不执行图**。

        执行发生在 ``GET /runs/{rid}/stream`` —— HiTL 之后前端要能重新
        订阅流,POST 与 stream 必须拆开(spec §3.3 决策 7)。

        用户消息由图的 ``load_context`` 写(带 ``run_id``),这里不重复写
        —— 两条路径都写就会出现两条一模一样的 user message。
        """
        from lumen_models.agent_team import AgentTeam

        team = (
            self.db.query(AgentTeam)
            .filter(
                AgentTeam.id == team_id,
                AgentTeam.tenant_id == self.tenant_id,
            )
            .first()
        )
        if team is None:
            raise RunNotFoundError("Team not found")

        try:
            conv = resolve_team_conversation(
                self.db,
                team_id=team_id,
                tenant_id=self.tenant_id,
                user_id=self.user_id,
                conversation_id=conversation_id,
                title_seed=(message or "")[:50],
            )
        except ValueError as exc:
            # 对话不存在 / 不属于这个团队 —— 映射成 400(fail closed:
            # 别泄露别的团队 / 别的租户的对话到底存不存在)。
            #
            # 不映射的话 ValueError 会一路冒到 FastAPI 变成 500,前端只看到
            # "Internal Server Error",没法区分「对话被别人删了」和
            # 「服务炸了」。常见触发:前端拿着刚被软删的 conversation_id
            # 再发一条。
            raise TeamRunError(str(exc)) from exc

        run = AgentRun(
            team_id=team_id,
            conversation_id=conv.id,
            user_id=self.user_id,
            tenant_id=self.tenant_id,
            status=AgentRunStatus.RUNNING,
            # thread_id 要 run id,先占位,flush 拿到 id 后再改写。
            thread_id="pending",
            checkpoint_ns="",
            msg_metadata={
                "request": {
                    "user_message": message,
                    "route_policy": route_policy,
                    "member_ids": list(member_ids) if member_ids else None,
                    # HiTL 开关(checkpointer 与 HiTL 是两件事:关掉 HiTL
                    # 仍然有持久化 checkpoint,只是图不中断)。
                    "enable_hil": enable_hil,
                }
            },
        )
        self.db.add(run)
        self.db.flush()  # 拿自增 id
        run.thread_id = f"team-{team_id}-conv-{conv.id}-run-{run.id}"
        self.db.commit()
        self.db.refresh(run)
        logger.info(
            "AgentRun started id=%s thread_id=%s team=%s conv=%s",
            run.id, run.thread_id, team_id, conv.id,
        )
        return run

    def get_run(self, run_id: int, team_id: Optional[int] = None) -> AgentRun:
        """按 (id, tenant) 取 run;``team_id`` 给了再校验团队归属。"""
        run = (
            self.db.query(AgentRun)
            .filter(AgentRun.id == run_id, AgentRun.tenant_id == self.tenant_id)
            .first()
        )
        if run is None:
            raise RunNotFoundError("Run not found")
        if team_id is not None and run.team_id != team_id:
            raise RunNotFoundError("Run not found")
        return run

    def list_runs(
        self,
        team_id: int,
        *,
        page: int = 1,
        page_size: int = 20,
        status: Optional[str] = None,
        include_archived: bool = False,
    ) -> Tuple[List[AgentRun], int]:
        """列团队下的 run(倒序),给 run 列表页用。

        P2-6:默认过滤掉 retention 已归档的 run(``archived_at`` 非空)。
        归档 = 超过 30 天保留窗口,还在 90 天硬删窗口内 —— 数据没丢,
        只是不该再出现在日常列表里。``include_archived=True`` 可以把
        归档数据一起捞出来(审计 / 历史回看用)。
        """
        query = self.db.query(AgentRun).filter(
            AgentRun.team_id == team_id,
            AgentRun.tenant_id == self.tenant_id,
        )
        if not include_archived:
            query = query.filter(AgentRun.archived_at.is_(None))
        if status:
            query = query.filter(AgentRun.status == status)
        total = query.count()
        rows = (
            query.order_by(AgentRun.created_at.desc())
            .offset((page - 1) * page_size)
            .limit(page_size)
            .all()
        )
        return rows, total

    # ------------------------------------------------------------------
    # HiTL 决策
    # ------------------------------------------------------------------
    def resume(
        self,
        run_id: int,
        action: str,
        payload: Optional[Dict[str, Any]] = None,
        *,
        team_id: Optional[int] = None,
    ) -> AgentRun:
        """记录用户决策,把 run 从"等待审批"放回 running。

        **这里不执行图** —— 前端拿回 ``{run_id, status}`` 后重新订阅
        ``GET /runs/{rid}/stream``,由 stream 端点从 checkpoint 续跑。
        拆开的原因:resume 的响应体是 JSON,SSE 走另一个端点,一个连接
        只干一件事(HiTL 后前端要能重连)。

        支持的 action:
          - ``approve``          —— plan 阶段:按原计划跑 worker
          - ``modify``           —— plan 阶段:``payload.workers`` 重选
            worker,``payload.aggregator_prompt`` 换聚合 prompt
          - ``approve_aggregate``—— result 阶段:确认进入聚合
          - ``reject``           —— 直接取消 run(图不再续跑)
          - ``retry_worker``     —— **未实现**,fail closed(见下)
        """
        run = self.get_run(run_id, team_id=team_id)
        if run.status not in (
            AgentRunStatus.AWAITING_PLAN,
            AgentRunStatus.AWAITING_RESULT,
        ):
            raise RunStateError(
                f"run {run_id} 当前状态是 {run.status},不接受 resume"
            )
        if action == "retry_worker":
            # fail closed:重跑单个 worker 需要"回滚到某个 checkpoint
            # 再重放该 worker",这依赖 LangGraph 的 checkpoint fork 语义,
            # 1.2 里没有稳定的公开 API。没实现之前明确报错,好过
            # 悄悄跑了个"看起来像重试"的全量重跑。
            raise TeamRunError(
                "retry_worker 暂未实现 —— 重跑单个 worker 需要 checkpoint "
                "fork,LangGraph 1.2 还没有稳定的公开接口"
            )

        decision: Dict[str, Any] = {"action": action}
        if payload:
            decision.update(payload)

        interrupt_payload = dict(run.interrupt_payload or {})
        interrupt_payload["decision"] = decision
        run.interrupt_payload = interrupt_payload
        run.awaiting_since_at = None

        if action == "reject":
            run.status = AgentRunStatus.CANCELLED
            run.error_message = "rejected by user"
            self.db.commit()
            self._inc_run_metric("rejected", run)
            logger.info("AgentRun %s rejected by user", run.id)
            return run

        run.status = AgentRunStatus.RUNNING
        self.db.commit()
        logger.info(
            "AgentRun %s resumed action=%s payload_keys=%s",
            run.id, action, sorted(payload.keys()) if payload else [],
        )
        return run

    # ------------------------------------------------------------------
    # checkpoint(时间旅行)
    # ------------------------------------------------------------------
    def list_checkpoints(self, run_id: int) -> List[CheckpointSummary]:
        """列 run 的 LangGraph checkpoint(新 → 旧)。"""
        run = self.get_run(run_id)
        saver = self._checkpointer()
        config = self._checkpoint_config(run)
        out: List[CheckpointSummary] = []
        for item in saver.list(config):
            metadata = item.metadata or {}
            checkpoint = item.checkpoint or {}
            parent = (item.parent_config or {}).get("configurable", {})
            # LangGraph 把"下一步要跑的节点"写进 channel_values 的
            # ``branch:to:<node>`` key —— 这就是 ``StateSnapshot.next``
            # 的数据来源,时间旅行面板靠它显示"这个 checkpoint 之后会跑啥"。
            channel_values = checkpoint.get("channel_values") or {}
            next_nodes = sorted(
                key[len("branch:to:"):]
                for key in channel_values
                if isinstance(key, str) and key.startswith("branch:to:")
            )
            out.append(
                CheckpointSummary(
                    checkpoint_id=str(
                        (item.config or {}).get("configurable", {}).get(
                            "checkpoint_id", ""
                        )
                    ),
                    parent_checkpoint_id=parent.get("checkpoint_id"),
                    step=int(metadata.get("step") or 0),
                    source=metadata.get("source"),
                    next_nodes=next_nodes,
                    # 时间戳在 checkpoint 字典的 ``ts`` 里(metadata 没有)。
                    created_at=_parse_ts(checkpoint.get("ts")),
                )
            )
        return out

    def get_checkpoint(self, run_id: int, checkpoint_id: str) -> Dict[str, Any]:
        """取单个 checkpoint 的完整内容(含 state 快照)。"""
        run = self.get_run(run_id)
        saver = self._checkpointer()
        config = self._checkpoint_config(run)
        config["configurable"]["checkpoint_id"] = checkpoint_id
        item = saver.get_tuple(config)
        if item is None:
            raise RunNotFoundError("Checkpoint not found")
        return {
            "checkpoint_id": checkpoint_id,
            "config": item.config,
            "checkpoint": item.checkpoint,
            "metadata": item.metadata,
            "parent_config": item.parent_config,
            "pending_writes": item.pending_writes,
        }

    # ------------------------------------------------------------------
    # 执行
    # ------------------------------------------------------------------
    async def stream(
        self, run_id: int, team_id: Optional[int] = None
    ) -> AsyncIterator[Dict[str, Any]]:
        """执行(或续跑)run,产出 SSE 事件字典 —— **并发安全的入口**。

        同一个 run 同时只允许一个执行流:第二个订阅(前端断线重连 / 用户
        手滑点两下)会等第一个跑完,然后回放终态,不会重复执行图、不会
        写两条一模一样的消息。

        ``team_id`` 给了就校验 run 的团队归属 —— SSE 端点跟
        ``GET /runs/{rid}`` / ``POST /runs/{rid}/resume`` 必须给出**一致**
        的授权结论(否则同一个资源在两个端点上一个 404 一个出流)。
        """
        lock = _acquire_run_lock(run_id)
        try:
            await asyncio.to_thread(lock.acquire)
        except BaseException:
            # 没拿到锁(事件循环被取消等)—— 只回收引用,不 release
            _release_run_lock(run_id, lock)
            raise
        try:
            async for event in self._stream_inner(run_id, team_id=team_id):
                yield event
        finally:
            lock.release()
            _release_run_lock(run_id, lock)

    async def _stream_inner(
        self, run_id: int, team_id: Optional[int] = None
    ) -> AsyncIterator[Dict[str, Any]]:
        """执行(或续跑)run,产出 SSE 事件字典。

        事件序列:

        - ``run_started``  —— 开始执行(``{"run_id", "thread_id", "status"}``)
        - ``node_start``   —— 某个图节点开始
        - ``node_end``     —— 某个图节点结束(带该节点的 state 摘要)
        - ``interrupt``    —— HiTL 中断(``{"phase", "payload"}``)
        - ``run_done``     —— 跑完(``{"status", "final_answer", ...}``)
        - ``error``        —— 出错(``{"error"}``),之后流关闭

        续跑判定:checkpoint 里 ``next`` 非空 → 图停在中断点,用
        ``input=None`` 从 checkpoint 继续;``values`` 有但 ``next`` 空 →
        图已跑完(回放);两者都空 → 全新启动。

        **但先过一道状态闸门**:终态 run 只回放不执行;``awaiting_*``
        (等审批)run **只回放 interrupt 也不执行** —— 审批没拿到决策之前
        绝不推进图,详见下面 awaiting 分支的注释。

        **为什么走同步 graph API**:``langgraph-checkpoint-postgres`` 的
        ``PostgresSaver`` 只有同步实现(``aget_tuple`` 在基类里直接
        ``raise NotImplementedError``),而 ``astream_events`` /
        ``aget_state`` 都要求异步 saver。所以这里用同步的
        ``graph.stream(...)``,并把整个图放进**单独一个线程**跑,事件用
        ``asyncio.Queue`` 搬回事件循环 —— SSE 仍然是流式的(节点一完成
        就发一条),不会等整张图跑完才吐数据。
        """
        run = self.get_run(run_id, team_id=team_id)
        trace_id = str(uuid.uuid4())

        if run.status in (
            AgentRunStatus.COMPLETED,
            AgentRunStatus.FAILED,
            AgentRunStatus.CANCELLED,
        ):
            # 终态 run:直接回放,不再执行(图再跑一遍会重复写 message)。
            yield {
                "event": "run_done",
                "data": {
                    "run_id": run.id,
                    "status": run.status,
                    "final_answer": run.final_answer,
                    "conversation_id": run.conversation_id,
                    "latency_ms": run.latency_ms,
                },
            }
            return

        if run.status in (
            AgentRunStatus.AWAITING_PLAN,
            AgentRunStatus.AWAITING_RESULT,
        ):
            # **等审批 —— 绝不推进图。**
            #
            # 这里之前没有闸门,是整个 HiTL 面最严重的洞:status 是
            # awaiting 时,checkpoint 里 ``state.next`` 非空 → 命中
            # "从 checkpoint 续跑"分支 → ``plan_review`` 读不到 decision
            # 就 ``return {}`` → 图继续扇出跑 worker → **审批被自动放行**。
            #
            # 触发路径全是日常操作(前端刷新页面 / run 列表页点"查看执行
            # 过程" / SSE 断线重连 / 第二个浏览器标签页),**不需要调
            # POST /resume** 就会执行 —— 等于审批门形同虚设,而且是静默
            # 的:前端拿到的是 run_done/completed,没有任何"被自动批准"的
            # 痕迹,决策还留在 interrupt_payload 里覆盖掉审计线索。
            #
            # 现在的契约:**status == awaiting ⟺ 还没拿到人的决策**。
            # 唯一的放行路径是 POST /resume —— 它把 status 改回 RUNNING
            # 并把决策写进 ``interrupt_payload['decision']``。
            # 这里只回放已存的 payload 让前端渲染审批控件,然后关流。
            payload = dict(run.interrupt_payload or {})
            phase = payload.get("phase") or (
                "result"
                if run.status == AgentRunStatus.AWAITING_RESULT
                else "plan"
            )
            payload.setdefault("phase", phase)
            logger.info(
                "AgentRun %s still awaiting %s approval — replay interrupt, "
                "not advancing the graph",
                run.id, phase,
            )
            yield {
                "event": "interrupt",
                "data": {
                    "run_id": run.id,
                    "phase": phase,
                    "payload": payload,
                },
            }
            return

        try:
            saver = self._checkpointer()
        except CheckpointUnavailableError as exc:
            yield {"event": "error", "data": {"error": str(exc)}}
            return

        graph = build_team_graph(
            checkpointer=saver,
            enable_hil=self._hil_enabled(run),
        )
        config = self._graph_config(run, trace_id)

        # 判定"全新启动 / 从 checkpoint 续跑 / 已跑完回放"。
        state = await asyncio.to_thread(graph.get_state, config)
        if state.next:
            graph_input: Any = None  # 从 checkpoint 续跑
        elif state.values:
            # 图已经跑完但 run 记录没更新(比如进程在 persist 之后崩了)
            # —— 用 checkpoint 里的 state 补齐 run 记录,别重跑。
            self._mark_completed(run, state.values, state.config)
            yield {
                "event": "run_done",
                "data": {
                    "run_id": run.id,
                    "status": run.status,
                    "final_answer": run.final_answer,
                    "conversation_id": run.conversation_id,
                    "latency_ms": run.latency_ms,
                },
            }
            return
        else:
            graph_input = self._initial_state(run)

        yield {
            "event": "run_started",
            "data": {
                "run_id": run.id,
                "thread_id": run.thread_id,
                "status": run.status,
                "conversation_id": run.conversation_id,
            },
        }

        queue: "asyncio.Queue[Tuple[str, Any]]" = asyncio.Queue()
        loop = asyncio.get_running_loop()

        def _drive_graph() -> None:
            """在独立线程里跑同步的图(同步 saver 只能这么用)。"""
            try:
                for chunk in graph.stream(
                    graph_input, config=config, stream_mode="debug"
                ):
                    loop.call_soon_threadsafe(queue.put_nowait, ("chunk", chunk))
                final_state = graph.get_state(config)
                loop.call_soon_threadsafe(queue.put_nowait, ("final", final_state))
            except BaseException as exc:  # noqa: BLE001
                loop.call_soon_threadsafe(queue.put_nowait, ("error", exc))

        threading.Thread(
            target=_drive_graph, name=f"team-run-{run_id}", daemon=True
        ).start()

        final_state: Any = None
        while True:
            kind, payload = await queue.get()
            if kind == "chunk":
                event = self._node_event(payload, trace_id)
                if event is not None:
                    yield event
            elif kind == "final":
                final_state = payload
                break
            else:  # error
                # 变量名用 ``err`` 而不是 ``exc`` —— ``exc`` 在上面的
                # ``except ... as exc`` 里已经绑过,类型检查器会把这里的
                # 赋值当成"在 except 块外给 except 变量赋值"。
                err = payload
                logger.exception("AgentRun %s execution failed", run.id, exc_info=err)
                self._mark_failed(run, err)
                yield {
                    "event": "error",
                    "data": {
                        "error": f"{type(err).__name__}: {err}",
                        "run_id": run.id,
                    },
                }
                return

        # 流结束:要么跑完了,要么停在 HiTL 中断点。以 checkpoint 的
        # ``next`` 为准(权威),不靠事件推断。
        if final_state.next:
            phase = _INTERRUPT_PHASE_BY_NODE.get(final_state.next[0], "plan")
            payload = self._build_interrupt_payload(phase, final_state.values)
            self._mark_awaiting(run, phase, payload, final_state.config)
            _inc_interrupt_metric(phase)
            yield {
                "event": "interrupt",
                "data": {
                    "run_id": run.id,
                    "phase": phase,
                    "payload": payload,
                },
            }
            return

        self._mark_completed(run, final_state.values, final_state.config)
        yield {
            "event": "run_done",
            "data": {
                "run_id": run.id,
                "status": run.status,
                "final_answer": run.final_answer,
                "conversation_id": run.conversation_id,
                "latency_ms": run.latency_ms,
            },
        }

    @staticmethod
    def _node_event(chunk: Dict[str, Any], trace_id: str) -> Optional[Dict[str, Any]]:
        """把 debug 流的一条 chunk 转成 node_start / node_end 事件。

        ``stream_mode="debug"`` 的 chunk 形状::

            {"type": "task",        "payload": {"id", "name", "input"}}
            {"type": "task_result", "payload": {"id", "name", "result"}}
            {"type": "checkpoint",  "payload": {...}}

        ``task`` = 节点开始,``task_result`` = 节点结束(``result`` 就是
        该节点的 state delta)。只关心图自己的节点,LangGraph 内部的
        chain / checkpoint 事件全部忽略。
        """
        chunk_type = chunk.get("type")
        if chunk_type not in ("task", "task_result"):
            return None
        payload = chunk.get("payload") or {}
        node = payload.get("name")
        if node not in _GRAPH_NODE_NAMES:
            return None
        if chunk_type == "task":
            return {
                "event": "node_start",
                "data": {"step": node, "trace_id": trace_id},
            }
        if payload.get("error"):
            # 节点内部抛错 —— 统一在流末尾报错,这里不重复发。
            return None
        return {
            "event": "node_end",
            "data": {
                "step": node,
                "trace_id": trace_id,
                **node_summary(node, payload.get("result")),
            },
        }

    # ------------------------------------------------------------------
    # 内部
    # ------------------------------------------------------------------
    def _checkpointer(self):
        """拿 checkpointer;不可用时抛 503 语义的异常(fail closed)。"""
        if not settings.LANGGRAPH_CHECKPOINT_ENABLED:
            raise CheckpointUnavailableError(
                "checkpoint 服务未启用(LANGGRAPH_CHECKPOINT_ENABLED=false)"
            )
        try:
            return CheckpointerService.get()
        except Exception as exc:  # noqa: BLE001
            raise CheckpointUnavailableError(
                f"checkpoint 服务不可用: {type(exc).__name__}: {exc}"
            ) from exc

    def _checkpoint_config(self, run: AgentRun) -> Dict[str, Any]:
        """给 checkpointer 直查用的 config(不带 db session)。"""
        return {
            "configurable": {
                "thread_id": run.thread_id,
                # LangGraph 1.2 顶层图 checkpoint_ns 恒为 "" —— 这里必须
                # 跟写入时一致,否则 list/get 查不到。
                "checkpoint_ns": run.checkpoint_ns or "",
            }
        }

    def _graph_config(self, run: AgentRun, trace_id: str) -> Dict[str, Any]:
        """给 graph.invoke/astream 用的 config(含 db session + trace)。"""
        config = self._checkpoint_config(run)
        config["configurable"].update(
            {
                "db": self.db,
                "trace_id": trace_id,
                "root_call_id": trace_id,
            }
        )
        return config

    def _hil_enabled(self, run: AgentRun) -> bool:
        """这次 run 要不要开 HiTL 中断(默认开)。

        checkpointer 与 HiTL 是**两件事**:关掉 HiTL 图不会中断,但
        checkpoint 照样写(持久化 / 时间旅行 / 崩溃恢复都还在)。
        """
        metadata = run.msg_metadata or {}
        request = metadata.get("request") or {}
        return bool(request.get("enable_hil", True))

    def _initial_state(self, run: AgentRun) -> Dict[str, Any]:
        """run 的初始图状态(从 ``msg_metadata.request`` 取回用户输入)。"""
        metadata = run.msg_metadata or {}
        request = metadata.get("request") or {}
        return {
            "team_id": run.team_id,
            "tenant_id": run.tenant_id,
            "user_id": run.user_id,
            "user_message": request.get("user_message") or "",
            "request_conversation_id": run.conversation_id,
            "request_member_ids": request.get("member_ids"),
            "request_route_policy": request.get("route_policy"),
            "run_id": run.id,
        }

    def _build_interrupt_payload(
        self, phase: str, values: Dict[str, Any]
    ) -> Dict[str, Any]:
        """按阶段拼 HiTL payload(前端据此渲染审批控件)。"""
        values = values or {}
        payload: Dict[str, Any] = {
            "phase": phase,
            "manager_reasoning": values.get("manager_reasoning"),
            "proposed_workers": list(values.get("chosen_member_ids") or []),
            "proposed_aggregator_prompt": values.get("aggregator_prompt_override"),
            "worker_outputs": [],
            "proposed_final_answer": None,
            "decision": None,
        }
        if phase == "result":
            # result 阶段:worker 已经跑完,用户看的是各 worker 的产出,
            # 确认后才进 aggregate。
            payload["worker_outputs"] = list(values.get("worker_outputs") or [])
        return payload

    def _mark_awaiting(
        self,
        run: AgentRun,
        phase: str,
        payload: Dict[str, Any],
        config: Optional[Dict[str, Any]] = None,
    ) -> None:
        run.status = (
            AgentRunStatus.AWAITING_PLAN
            if phase == "plan"
            else AgentRunStatus.AWAITING_RESULT
        )
        run.interrupt_payload = payload
        run.awaiting_since_at = datetime.utcnow()
        if config:
            run.latest_checkpoint_id = (
                (config.get("configurable") or {}).get("checkpoint_id")
            )
        self.db.commit()

    def _mark_completed(
        self,
        run: AgentRun,
        values: Dict[str, Any],
        config: Optional[Dict[str, Any]] = None,
    ) -> None:
        values = values or {}
        run.status = AgentRunStatus.COMPLETED
        run.final_answer = values.get("final_answer")
        run.awaiting_since_at = None
        metadata = dict(run.msg_metadata or {})
        metadata.update(
            {
                "routing_decision": list(values.get("routing_decision") or []),
                "worker_outputs": list(values.get("worker_outputs") or []),
                "policy_used": values.get("policy"),
                "manager_reasoning": values.get("manager_reasoning"),
            }
        )
        run.msg_metadata = metadata
        if config:
            run.latest_checkpoint_id = (
                (config.get("configurable") or {}).get("checkpoint_id")
            )
        started_at = run.created_at or datetime.utcnow()
        run.latency_ms = int(
            (datetime.utcnow() - started_at).total_seconds() * 1000
        )
        self.db.commit()
        self._inc_run_metric("completed", run)

    def _mark_failed(self, run: AgentRun, exc: Exception) -> None:
        run.status = AgentRunStatus.FAILED
        run.error_message = f"{type(exc).__name__}: {exc}"
        run.awaiting_since_at = None
        self.db.commit()
        self._inc_run_metric("errored", run)

    def _inc_run_metric(self, status: str, run: AgentRun) -> None:
        """M39 T1.17 指标:run 终态计数 + 耗时分布。"""
        try:
            from lumen_core.metrics import (
                team_run_duration_seconds,
                team_run_started_total,
            )

            team_run_started_total.labels(status=status).inc()
            team_run_duration_seconds.labels(status=status).observe(
                max(run.latency_ms, 0) / 1000.0
            )
        except Exception:  # noqa: BLE001
            # 指标失败不能影响主流程
            logger.debug("team run metrics failed", exc_info=True)


def _inc_interrupt_metric(phase: str) -> None:
    """M39 T1.17 指标:HiTL 中断计数(按阶段)。"""
    try:
        from lumen_core.metrics import team_run_interrupt_total

        team_run_interrupt_total.labels(phase=phase).inc()
    except Exception:  # noqa: BLE001
        logger.debug("team interrupt metrics failed", exc_info=True)


def _parse_ts(raw: Any) -> Optional[datetime]:
    """checkpoint metadata 的 ``ts``(ISO 字符串)→ datetime。"""
    if not raw:
        return None
    if isinstance(raw, datetime):
        return raw
    try:
        return datetime.fromisoformat(str(raw).replace("Z", "+00:00"))
    except Exception:  # noqa: BLE001
        return None


def dumps(payload: Any) -> str:
    """SSE data 字段的 JSON 序列化(统一 ensure_ascii=False)。"""
    return json.dumps(payload, ensure_ascii=False, default=str)
