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
import logging
import threading
import time
import uuid
from dataclasses import dataclass
from datetime import datetime
from typing import Any, AsyncIterator, Dict, List, Optional, Tuple

from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from lumen_core.checkpointer import CheckpointerService
from lumen_core.config import settings
from lumen_core.database import SessionLocal
from lumen_models.agent_team_run import AgentRun, AgentRunStatus
from lumen_schemas.agent_team_run import CheckpointSummary
from lumen_services.agents.exec_gate import (
    acquire_exec_lease,
    new_exec_owner,
    release_exec_lease,
)
from lumen_services.agents.run_cleanup import (
    clear_interrupt_payload,
    drop_orphan_user_message,
)
from lumen_services.agents.run_reaper import touch_run
from lumen_services.agents.state_graph import build_team_graph, node_summary
from lumen_services.agents.team import resolve_team_conversation

try:  # psycopg 是 langgraph-checkpoint-postgres 的硬依赖,但别硬崩
    import psycopg

    _PG_ERRORS: Tuple[type[BaseException], ...] = (psycopg.Error,)
except ImportError:  # pragma: no cover - 没装 psycopg 时退化成"不翻译"
    _PG_ERRORS = ()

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

# 进度心跳的最小间隔(秒)。图每推进一个节点都会推一次 ``updated_at``,
# 节流一下,免得节点密集的图把 MySQL 打满(心跳只是兜底信号,精度到
# 十秒完全够 —— reaper 的 stale 阈值是分钟级)。
_HEARTBEAT_MIN_INTERVAL = 10.0

# checkpoint 列表的默认条数 / 上限。
#
# **必须有上限**:``saver.list`` 不带 limit 时不拼 LIMIT,而它执行的
# SELECT 会把每个 checkpoint 的完整 blob(含整段对话 history)拉回来
# 反序列化 —— 数据量 O(n²)。长 run 一次能拉回几十 MB,再叠上"同步 PG
# 调用堵住事件循环",一个请求就能把整个后端拖停。
#
# 上限取 500:正常 run 的 checkpoint 数量在个位数到几十,500 足够覆盖
# "时间旅行面板要看的全部",又不会让单个请求失控。
DEFAULT_CHECKPOINT_LIMIT = 100
MAX_CHECKPOINT_LIMIT = 500

# checkpoint state 里需要脱敏的字段 —— 命中就替换成 ``<redacted>``。
#
# **为什么要脱敏**:LangGraph 的 state 快照里带着
# ``workers_by_id[*].agent_dict.prompt_template``(agent 的系统提示词)和
# ``manager_kb_history_entry``(KB 检索片段)。这些内容同租户内本来也能
# 从 agent / KB 的 API 拿到,**不是跨租户泄露**;问题在于把它们原样摊
# 到 ``GET /runs/{rid}/checkpoints/{cid}`` 的响应上,等于把内部 prompt
# 变成公开 API 契约的一部分 —— 前端一旦依赖上(现在是 ``JSON.stringify``
# 直接 dump),以后想改就得走 breaking change。
#
# 脱敏后前端仍能看时间旅行的**结构**(哪些 key、什么 step、哪些分支),
# 只是看不到 prompt 原文。
_REDACTED = "<redacted>"
_REDACT_KEYS = frozenset(
    {
        "prompt_template",
        "system_prompt",
        "manager_kb_history_entry",
    }
)


def _is_node_progress(chunk: Any) -> bool:
    """这条 debug chunk 是不是"图节点有进展"。

    只有图自己的节点(``_GRAPH_NODE_NAMES``)算进展 —— LangGraph 内部的
    chain / checkpoint 事件不代表图在往前走。
    """
    if not isinstance(chunk, dict):
        return False
    if chunk.get("type") not in ("task", "task_result"):
        return False
    payload = chunk.get("payload") or {}
    return payload.get("name") in _GRAPH_NODE_NAMES


# 每个 run 一把进程内锁:防止同一个 run 被并发执行两次(前端断线重连
# / 重复订阅 stream 时,第二个订阅会等第一个跑完,然后回放终态)。
#
# 用 ``threading.Lock`` 而不是 ``asyncio.Lock``:后者绑定 event loop,
# 而 TestClient 每个请求可能起新 loop —— 跨 loop 用会抛
# "is bound to a different event loop"。这里用 to_thread 拿锁,不阻塞
# 事件循环。
_RUN_LOCKS: Dict[int, Tuple[threading.Lock, int]] = {}
_RUN_LOCKS_GUARD = threading.Lock()

# 等锁时的轮询间隔(秒)。够小 → 抢锁延迟低;够大 → 不忙等烧 CPU。
_RUN_LOCK_POLL_INTERVAL = 0.05

# 跨进程执行租约(MySQL CAS)的轮询间隔(秒)。跟进程内锁的轮询分开
# 调:租约的 CAS 要打 DB,间隔太大延迟明显,太小又把 MySQL 打满。
# 所以从 ``_EXEC_LEASE_POLL_MIN`` 起步,每次失败翻倍,封顶
# ``_EXEC_LEASE_POLL_MAX``。
_EXEC_LEASE_POLL_MIN = 0.05
_EXEC_LEASE_POLL_MAX = 1.0

# run 的终态集合 —— 到了这些状态就只回放,不再执行图。
_TERMINAL_STATUSES = (
    AgentRunStatus.COMPLETED,
    AgentRunStatus.FAILED,
    AgentRunStatus.CANCELLED,
)

# 等人工审批的状态 —— 绝不推进图(HiTL 审批门)。
_AWAITING_STATUSES = (
    AgentRunStatus.AWAITING_PLAN,
    AgentRunStatus.AWAITING_RESULT,
)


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


class _RunLockHandle:
    """一次 run 执行锁的**持有权凭证**(P2-5 并发修复)。

    持有权可以在「主线程(事件循环)」和「后台图线程」之间**移交**:

    - 主线程在客户端断线时**不能**直接释放锁 —— 后台线程还在跑图,
      锁一放,第二个订阅者就能并发启动第二张图(同一个 ``thread_id``
      → checkpoint 互相覆盖 + 重复写 message)。
    - 所以后台线程启动前把持有权 ``handoff_to_worker()`` 交出去,
      主线程之后调 ``release()`` 变成 no-op,由后台线程跑完自己释放。

    引用计数(``_acquire_run_lock`` / ``_release_run_lock``)也跟着持有权
    走:谁最后释放谁递减一次,锁表不会泄漏。
    """

    def __init__(self, run_id: int, lock: threading.Lock) -> None:
        self.run_id = run_id
        self._lock = lock
        # main → 主线程持有;worker → 已移交给后台线程;released → 已释放
        self._state = "main"
        self._guard = threading.Lock()

    def try_acquire(self) -> bool:
        """非阻塞地试拿锁 —— 拿不到返回 False(**不阻塞事件循环**)。"""
        if not self._lock.acquire(blocking=False):
            return False
        with self._guard:
            if self._state == "main":
                return True
        # 状态已经不是 main(理论上走不到)—— 把锁退回去。
        self._lock.release()
        return False

    def handoff_to_worker(self) -> None:
        """把持有权交给后台线程(必须在 ``Thread.start()`` **之前**调)。"""
        with self._guard:
            if self._state == "main":
                self._state = "worker"

    def release(self) -> None:
        """主线程释放。已移交给后台线程时是 no-op。"""
        with self._guard:
            if self._state != "main":
                return
            self._state = "released"
        self._lock.release()
        _release_run_lock(self.run_id, self._lock)

    def release_by_worker(self) -> None:
        """后台线程释放(线程没起来时由主线程代劳)。"""
        with self._guard:
            if self._state == "released":
                return
            self._state = "released"
        self._lock.release()
        _release_run_lock(self.run_id, self._lock)

    def abandon(self) -> None:
        """没拿到锁就放弃(超时 / 取消)—— 只回收引用,**不释放锁**。

        锁不是我们拿到的,不能 release —— 否则会把**别人**正在跑的
        执行门打开。
        """
        with self._guard:
            if self._state == "released":
                return
            self._state = "released"
        _release_run_lock(self.run_id, self._lock)


def _acquire_run_lock_handle(run_id: int) -> _RunLockHandle:
    """取(必要时建)run 的执行锁,登记一次引用,返回持有权凭证。"""
    return _RunLockHandle(run_id, _acquire_run_lock(run_id))


class _ExecLeaseHandle:
    """跨进程执行租约(评审 新发现①)的**持有权凭证**。

    跟 ``_RunLockHandle`` 一个思路:租约必须在"主线程 → 后台图线程"之间
    **移交**,不能在客户端断线时提前释放 —— 客户端断了图还在跑,租约一
    放,别的进程就能并发执行同一个 run(这正是这个闸门要挡的事)。

    - ``main``    —— 主线程持有;
    - ``worker``  —— 已移交给后台线程;
    - ``released``—— 已释放。
    """

    def __init__(self, run_id: int, owner: str) -> None:
        self.run_id = run_id
        self.owner = owner
        self._state = "main"
        self._guard = threading.Lock()

    def handoff_to_worker(self) -> None:
        """把持有权交给后台线程(必须在 ``Thread.start()`` **之前**调)。"""
        with self._guard:
            if self._state == "main":
                self._state = "worker"

    def release(self) -> None:
        """主线程释放。已移交给后台线程时是 no-op。"""
        with self._guard:
            if self._state != "main":
                return
            self._state = "released"
        _release_exec_lease_sync(self.run_id, self.owner)

    def release_by_worker(self) -> None:
        """后台线程释放(线程没起来时由主线程代劳)。"""
        with self._guard:
            if self._state == "released":
                return
            self._state = "released"
        _release_exec_lease_sync(self.run_id, self.owner)


def _release_exec_lease_sync(run_id: int, owner: str) -> None:
    """同步释放租约 —— 用**独立的短命 session**。

    不能复用请求级 session(主线程)或后台线程的 session(可能正处于
    pending rollback 状态)。独立 session 只做一次 UPDATE + commit,
    失败也不影响主流程(调用方负责兜底)。
    """
    from lumen_core.database import SessionLocal

    db = None
    try:
        db = SessionLocal()
        release_exec_lease(db, run_id, owner)
    except Exception:  # noqa: BLE001
        logger.warning(
            "release exec lease for run %s failed", run_id, exc_info=True
        )
    finally:
        if db is not None:
            try:
                db.close()
            except Exception:  # noqa: BLE001
                pass


async def _acquire_run_lock_handle_async(
    handle: _RunLockHandle, timeout: float
) -> bool:
    """在事件循环里等锁 —— **可取消**,超时返回 False。

    之前是 ``await asyncio.to_thread(lock.acquire)``:``to_thread`` 一旦
    开始跑就**取消不掉** —— 请求被取消 / 客户端断线时,那个线程仍然
    阻塞在 ``acquire()`` 上;等锁被放出来它就把锁拿走了,而调用方早就
    不在了 → **锁被永久占住**,这个 run 再也跑不了(而且没人知道是谁
    占的)。

    改成**非阻塞试拿 + ``await asyncio.sleep`` 轮询**:
    - 不占线程,取消随时生效(``asyncio.sleep`` 会被 CancelledError 打断);
    - 超时后干净地放弃(``abandon()`` 只回收引用,不碰别人的锁)。
    """
    deadline = time.monotonic() + timeout
    while True:
        if handle.try_acquire():
            return True
        if time.monotonic() >= deadline:
            return False
        await asyncio.sleep(_RUN_LOCK_POLL_INTERVAL)


class TeamRunError(Exception):
    """TeamRunner 的基类异常(facade 层,不带 HTTP 语义)。"""

    status_code = 400


class RunNotFoundError(TeamRunError):
    """run 不存在,或不属于当前租户 / 团队(IDOR 一律 404)。"""

    status_code = 404


class RunStateError(TeamRunError):
    """run 当前状态不允许该操作(如对已完成的 run 调 resume)。"""

    status_code = 409


class RunBusyError(TeamRunError):
    """同一个 run 正在被执行,第二个订阅者等锁超时 → 409。

    不是 503:服务端是好的,只是**这个 run** 已经被别人占着了。
    前端应该提示「该 run 正在执行中」并稍后重试,而不是当成故障。
    """

    status_code = 409


class CheckpointUnavailableError(TeamRunError):
    """checkpointer 不可用(PG 没起 / 未启用)→ 503。"""

    status_code = 503


@dataclass
class RunStartResult:
    """``start_idempotent`` 的返回值 —— run + 这次是不是「重放」。

    ``replayed=True`` 表示:客户端带着幂等键重发了一个**已经存在**的
    run,服务端没有新建任何东西,只是把原来那条原样返回。
    """

    run: AgentRun
    replayed: bool


def _is_pg_error(exc: BaseException) -> bool:
    """异常是不是"PG / checkpointer 不可用"这一类。

    ``psycopg_pool.PoolTimeout`` 也算 —— psycopg 3.3 里它继承自
    ``psycopg.OperationalError``,所以一个 ``psycopg.Error`` 基类就够。
    """
    return bool(_PG_ERRORS) and isinstance(exc, _PG_ERRORS)


def _pg_unavailable(exc: BaseException) -> CheckpointUnavailableError:
    """PG 异常 → 503 语义的异常(fail closed,不假装能跑)。"""
    return CheckpointUnavailableError(
        f"checkpoint 服务(PG)不可用: {type(exc).__name__}: {exc}"
    )


class TeamRunner:
    """M39 ``/runs`` 系列的 facade。

    构造一次、复用:``TeamRunner(db, tenant_id, user_id)``。
    所有查询都带 tenant 过滤,防止跨租户 IDOR。

    **用户级过滤(2026-12-22 隔离审查)**:run 记录里存着**发起人的
    messages / final_answer / 审批历史**,同租户的另一个用户拿到
    ``run_id`` 就能读到这些内容。所以除租户过滤外,``get_run`` /
    ``list_runs`` 还要按 ``user_id`` 收窄 —— 只有发起人自己(以及超管)
    能看到。

    超管(``is_superuser=True``)保留租户级视图:排障 / 审计需要看到
    全租户的 run。
    """

    def __init__(
        self,
        db: Session,
        tenant_id: int,
        user_id: int,
        *,
        is_superuser: bool = False,
    ) -> None:
        self.db = db
        self.tenant_id = tenant_id
        self.user_id = user_id
        self.is_superuser = is_superuser

    # ------------------------------------------------------------------
    # 过滤helper
    # ------------------------------------------------------------------
    def _scope_user(self, query):
        """把 run 查询收窄到**当前用户**(超管除外)。

        ⚠️ **不要**把它套在 ``find_by_client_run_id`` 上:那个查询是
        幂等键的**全局查找**(租户内),查到别人用过的 key 时要由
        ``_assert_idempotency_replayable`` 抛 409("换个 key"),而不是
        当成"不存在"然后去 INSERT —— 那会撞唯一索引
        ``uq_run_tenant_client_run_id`` 变成 500。
        """
        if self.is_superuser:
            return query
        return query.filter(AgentRun.user_id == self.user_id)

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
        client_run_id: Optional[str] = None,
    ) -> AgentRun:
        """建一条 run 记录(status=running),**不执行图**。

        执行发生在 ``GET /runs/{rid}/stream`` —— HiTL 之后前端要能重新
        订阅流,POST 与 stream 必须拆开(spec §3.3 决策 7)。

        用户消息由图的 ``load_context`` 写(带 ``run_id``),这里不重复写
        —— 两条路径都写就会出现两条一模一样的 user message。

        幂等键(``client_run_id``)的语义见 ``start_idempotent`` —— 这里
        只关心"建一条新 run",重复提交的场景走 ``start_idempotent``。
        """
        return self.start_idempotent(
            team_id=team_id,
            message=message,
            conversation_id=conversation_id,
            route_policy=route_policy,
            member_ids=member_ids,
            enable_hil=enable_hil,
            client_run_id=client_run_id,
        ).run

    def start_idempotent(
        self,
        *,
        team_id: int,
        message: str,
        conversation_id: Optional[int] = None,
        route_policy: Optional[str] = None,
        member_ids: Optional[List[int]] = None,
        enable_hil: bool = True,
        client_run_id: Optional[str] = None,
    ) -> "RunStartResult":
        """建 run 记录,支持幂等键 —— 返回 ``(run, replayed)``。

        **为什么需要幂等键**:客户端超时重试是最常见的触发场景 —— 第一
        个 ``POST /runs`` 其实已经在服务端建好了 run,只是响应没回来,
        客户端重发 → **第二个 run + 第二条 Conversation**,而只有被
        stream 的那个会有消息 → 另一条永远空转但污染会话列表。

        **语义**(跟 Stripe 等幂等 API 一致):

        - 没带 ``client_run_id`` → 每次都建新 run(老行为);
        - 带了且**已经存在** → 返回那一条已有的 run,``replayed=True``,
          **不建第二条 Conversation、不建第二个 run**;
        - 带了但**不存在** → 建新的,并把 key 写进
          ``AgentRun.client_run_id``(唯一索引
          ``uq_run_tenant_client_run_id (tenant_id, client_run_id)``
          兜底并发)。

        **查找必须发生在 resolve 对话之前**:``resolve_team_conversation``
        在 ``conversation_id is None`` 时会**新建**一条 Conversation 并
        立刻 commit —— 幂等重放如果先解析对话,就会留下一条没人用的
        空对话。

        **并发兜底**:两个请求拿着同一个 key 同时进来,都查到"不存在",
        然后同时 INSERT → 唯一索引让其中一个撞 1062 Duplicate entry。
        撞上的那个 rollback 掉自己(连带它刚建的那条空对话),然后重新
        查一次 → 返回先到那个的 run。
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

        # --- 幂等重放:必须在 resolve 对话之前 ---
        if client_run_id:
            existing = self.find_by_client_run_id(client_run_id)
            if existing is not None:
                self._assert_idempotency_replayable(existing, team_id)
                logger.info(
                    "AgentRun idempotent replay id=%s client_run_id=%s",
                    existing.id, client_run_id,
                )
                return RunStartResult(run=existing, replayed=True)

        created_conversation = conversation_id is None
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
            client_run_id=client_run_id,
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
        try:
            self.db.flush()  # 拿自增 id
            run.thread_id = f"team-{team_id}-conv-{conv.id}-run-{run.id}"
            self.db.commit()
        except IntegrityError:
            # 并发幂等撞车:唯一索引 ``uq_run_tenant_client_run_id`` 拦下了
            # 第二个 INSERT(1062 Duplicate entry)。回滚自己,重新查一次
            # → 返回先到那个请求建的 run。
            self.db.rollback()
            if client_run_id:
                existing = self.find_by_client_run_id(client_run_id)
                if existing is not None:
                    # 先把自己刚建的那条空对话删掉(没 run / 消息引用它)。
                    # 顺序很重要:下面的归属校验可能抛错,抛错时这条
                    # conversation 已经在**另一个**事务里 commit 过了
                    #(resolve_team_conversation 建的),rollback 撤不掉 ——
                    # 不先删就留下一条没人用的空对话。
                    if created_conversation:
                        self._drop_empty_conversation(conv.id)
                    self._assert_idempotency_replayable(existing, team_id)
                    logger.info(
                        "AgentRun idempotent race resolved id=%s "
                        "client_run_id=%s",
                        existing.id, client_run_id,
                    )
                    return RunStartResult(run=existing, replayed=True)
            raise

        self.db.refresh(run)
        # 启动计数(评审 低-1):建出 run 记录就打一次。
        # 只在**真正新建**时打 —— 幂等重放不能再打一次,否则启动数会虚高。
        self._inc_started_metric()
        logger.info(
            "AgentRun started id=%s thread_id=%s team=%s conv=%s",
            run.id, run.thread_id, team_id, conv.id,
        )
        return RunStartResult(run=run, replayed=False)

    def _assert_idempotency_replayable(
        self, existing: AgentRun, team_id: int
    ) -> None:
        """幂等重放前的归属校验 —— 不通过就 fail closed(409)。

        同一个 ``Idempotency-Key`` 只允许被**同一个用户**在**同一个团队**上
        复用。两种越界都要拒:

        - **换团队**:key 被用到别的团队上了 → 会把别的团队的 run 返给
          调用方(虽然同租户,但那是另一个团队的上下文)。
        - **换用户**:key 被同租户的另一个用户用过了 → 直接把**别人**的
          run 记录返给调用方 —— 里面有 messages / final_answer /
          审批历史(谁批准了什么)。这是跨用户的信息泄露面:幂等键虽然
          是调用方自己生成的,但"复用 / 猜到别人的 key"不该换来别人的
          数据。

        两条都用 ``RunStateError``(409)—— 语义是"这个 key 你用不了,
        换个 key",不是权限错误。用 403 会把"这个 key 存在过"这件事
        也泄露出去,跟"别人的 run 不存在"混在一起反而更难排查。
        """
        if existing.team_id != team_id:
            raise RunStateError(
                f"Idempotency-Key 已用于团队 {existing.team_id},"
                f"不能用于团队 {team_id}"
            )
        if existing.user_id != self.user_id:
            # 不带出 user_id 的具体值 —— 够调用方知道"换个 key"就行。
            raise RunStateError(
                "Idempotency-Key 已用于另一个用户创建的 run,"
                "不能用于当前用户"
            )

    def find_by_client_run_id(self, client_run_id: str) -> Optional[AgentRun]:
        """按幂等键查本租户下已有的 run(没有则 None)。"""
        return (
            self.db.query(AgentRun)
            .filter(
                AgentRun.tenant_id == self.tenant_id,
                AgentRun.client_run_id == client_run_id,
            )
            .first()
        )

    def _drop_empty_conversation(self, conversation_id: int) -> None:
        """删掉并发幂等撞车时自己刚建的那条空对话。

        只删**自己刚建的**(没给 ``conversation_id`` 的那种)—— 那条
        对话此刻没有任何 run / 消息引用,留着就是在会话列表里多一条
        没人用的空对话(正是幂等键要消灭的现象)。

        删不掉就算了 —— 清理失败不该把整个请求变成 500(主流程已经
        拿到正确的 run 了)。
        """
        from lumen_models.chat import Conversation, Message

        try:
            has_messages = (
                self.db.query(Message.id)
                .filter(Message.conversation_id == conversation_id)
                .first()
            )
            if has_messages is not None:
                return
            self.db.query(Conversation).filter(
                Conversation.id == conversation_id
            ).delete(synchronize_session=False)
            self.db.commit()
        except Exception:  # noqa: BLE001
            logger.warning(
                "failed to drop empty conversation %s after idempotency "
                "race",
                conversation_id, exc_info=True,
            )
            try:
                self.db.rollback()
            except Exception:  # noqa: BLE001
                pass

    def get_run(
        self,
        run_id: int,
        team_id: Optional[int] = None,
        for_update: bool = False,
    ) -> AgentRun:
        """按 (id, tenant, user) 取 run;``team_id`` 给了再校验团队归属。

        ``for_update=True`` → ``SELECT ... FOR UPDATE``:把行锁住,直到
        本事务提交/回滚。并发写同一行时(比如两个 POST /resume)第二个
        事务会**阻塞**在读上,等第一个提交后才拿到最新值 —— 不会读到
        别人还没提交的中间态,也不会两个都基于同一份旧值写。

        **归属过滤**:run 里存着发起人的会话内容,同租户其他用户拿到
        ``run_id`` 也不该读到 —— 查不到就抛 ``RunNotFoundError``
        (404),跟"这个 run 不存在"一样,不泄露"它存在但不属于你"。
        """
        query = self.db.query(AgentRun).filter(
            AgentRun.id == run_id, AgentRun.tenant_id == self.tenant_id
        )
        query = self._scope_user(query)
        if for_update:
            query = query.with_for_update()
        run = query.first()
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

        **归属过滤**:列表只返回**当前用户**发起的 run —— run 里带着
        发起人的会话内容和审批历史,租户内共享会让别人的 prompt /
        回答互相可见。
        """
        query = self.db.query(AgentRun).filter(
            AgentRun.team_id == team_id,
            AgentRun.tenant_id == self.tenant_id,
        )
        query = self._scope_user(query)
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
        # **并发 resume 的处理**:两个 POST /resume 同时进来,都读到
        # status=awaiting,都会写 decision —— 后写的覆盖先写的,而且两个
        # 都把 status 改回 RUNNING,后续会有**两个** stream 订阅者各自
        # 启动第二张图(同一个 thread_id → checkpoint 互相覆盖 +
        # 重复写 message)。
        # 用 ``SELECT ... FOR UPDATE`` 把两个事务串起来:第二个等到
        # 第一个提交后才读,读到的是 RUNNING → 409(fail closed)。
        run = self.get_run(run_id, team_id=team_id, for_update=True)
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
            # 终态:审批面板不该再出现(中-5)。decision 挪进
            # msg_metadata 存档,不会丢审计信息。
            clear_interrupt_payload(run)
            # 终态:跨进程执行租约清空(评审 新发现①)。
            run.exec_owner = None
            # 先把 latency 读出来再 commit —— commit 之后属性过期,
            # 再读会触发一次多余的 lazy refresh SELECT。
            latency_ms = run.latency_ms or 0
            self.db.commit()
            self._inc_run_metric("rejected", latency_ms)
            logger.info("AgentRun %s rejected by user", run.id)
            return run

        run.status = AgentRunStatus.RUNNING
        # 跨进程执行租约清空(评审 新发现①):resume 只是把 run 放回
        # running,真正执行要等前端重新订阅 stream —— 那时才会重新
        # 拿租约。这里必须清空,否则残留的 owner 会挡住新订阅者。
        run.exec_owner = None
        self.db.commit()
        logger.info(
            "AgentRun %s resumed action=%s payload_keys=%s",
            run.id, action, sorted(payload.keys()) if payload else [],
        )
        return run

    # ------------------------------------------------------------------
    # checkpoint(时间旅行)
    # ------------------------------------------------------------------
    def list_checkpoints(
        self,
        run_id: int,
        *,
        limit: int = DEFAULT_CHECKPOINT_LIMIT,
    ) -> List[CheckpointSummary]:
        """列 run 的 LangGraph checkpoint(新 → 旧)—— 同步版。

        **``limit`` 不是可选项**:``saver.list`` 在 ``limit=None`` 时
        **不拼 LIMIT**,而它执行的 SELECT 会把每个 checkpoint 的**完整
        blob**(含整段对话 history)和 pending_writes 全部拉回来反序列化
        —— 数据量是 O(n²)。长 run 一次能拉回几十 MB。

        async 端点请用 :meth:`list_checkpoints_async`(不阻塞事件循环)。
        """
        run = self.get_run(run_id)
        return self._checkpoint_summaries(self._run_spec(run), limit=limit)

    async def list_checkpoints_async(
        self,
        run: AgentRun,
        *,
        limit: int = DEFAULT_CHECKPOINT_LIMIT,
    ) -> List[CheckpointSummary]:
        """async 端点用的版本 —— PG 查询丢线程池,不阻塞事件循环。

        ``run`` 由调用方查好(**带 team_id 校验**)—— 免掉一次重复查询,
        也把"授权校验只做一半"的隐患收敛到一处(以前这里会再查一次
        run,而且那次查询不带 team_id)。

        **为什么必须 to_thread**:``saver.list`` 是同步的 PG 往返,直接
        在 ``async def`` 里调会把整个事件循环堵住(这段时间所有请求
        都停摆)。项目里 ``graph.get_state`` 已经是这个写法。
        """
        spec = self._run_spec(run)
        return await asyncio.to_thread(
            self._checkpoint_summaries, spec, limit=limit
        )

    def _checkpoint_summaries(
        self,
        spec: Dict[str, Any],
        *,
        limit: int = DEFAULT_CHECKPOINT_LIMIT,
    ) -> List[CheckpointSummary]:
        """真正查 PG 并把 checkpoint 拍成 summary(不碰 DB session)。"""
        saver = self._checkpointer()
        config = self._checkpoint_config(spec)
        out: List[CheckpointSummary] = []
        try:
            items = list(saver.list(config, limit=limit))
        except Exception as exc:  # noqa: BLE001
            # PG 挂了 → 503(不是 500)
            if _is_pg_error(exc):
                raise _pg_unavailable(exc) from exc
            raise
        for item in items:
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

    def get_checkpoint(self, run: AgentRun, checkpoint_id: str) -> Dict[str, Any]:
        """取单个 checkpoint 的内容(state 快照**已脱敏**)。

        ``run`` 由调用方查好(**带 team_id 校验**)—— 以前这里自己又查了
        一次 run,而且那次查询**不带 team_id**,等于"授权校验只做了一半"
        (API 层兜底,谁直接调 runner 就没兜底了)。
        """
        saver = self._checkpointer()
        config = self._checkpoint_config(self._run_spec(run))
        config["configurable"]["checkpoint_id"] = checkpoint_id
        try:
            item = saver.get_tuple(config)
        except Exception as exc:  # noqa: BLE001
            # PG 挂了 → 503(不是 500)
            if _is_pg_error(exc):
                raise _pg_unavailable(exc) from exc
            raise
        if item is None:
            raise RunNotFoundError("Checkpoint not found")
        return {
            "checkpoint_id": checkpoint_id,
            "config": item.config,
            "checkpoint": _redact_checkpoint_state(item.checkpoint),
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
        写两条一模一样的消息。等锁超时会抛 ``RunBusyError``(409)。

        ``team_id`` 给了就校验 run 的团队归属 —— SSE 端点跟
        ``GET /runs/{rid}`` / ``POST /runs/{rid}/resume`` 必须给出**一致**
        的授权结论(否则同一个资源在两个端点上一个 404 一个出流)。
        """
        handle = _acquire_run_lock_handle(run_id)
        try:
            acquired = await _acquire_run_lock_handle_async(
                handle, self._lock_timeout()
            )
        except BaseException:
            # 事件循环被取消(客户端断线)—— 只回收引用,不碰锁。
            handle.abandon()
            raise
        if not acquired:
            handle.abandon()
            raise RunBusyError(
                f"run {run_id} 正在执行中,等待执行锁超过 "
                f"{self._lock_timeout()} 秒仍未拿到 —— 请稍后重试"
            )
        try:
            async for event in self._stream_inner(
                run_id, team_id=team_id, handle=handle
            ):
                yield event
        finally:
            # 持有权移交给后台线程之后这里就是 no-op —— 客户端断线不会
            # 提前放锁(放了第二个订阅者就能并发跑第二张图)。
            handle.release()

    async def _stream_inner(
        self,
        run_id: int,
        team_id: Optional[int] = None,
        handle: Optional[_RunLockHandle] = None,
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

        **后台线程自己开 DB session + 自己落终态**(见 ``_drive_graph``):
        请求级 session 不是线程安全的,ORM 对象也不能跨线程读。
        """
        run = self.get_run(run_id, team_id=team_id)
        trace_id = str(uuid.uuid4())
        # 后台线程只认这个纯值快照,不碰 ORM 对象(跨线程读 ORM 属性
        # 会触发 lazy refresh SELECT → InterfaceError)。
        spec = self._run_spec(run)

        if run.status in _TERMINAL_STATUSES:
            # 终态 run:直接回放,不再执行(图再跑一遍会重复写 message)。
            yield {
                "event": "run_done",
                "data": self._snapshot(run),
            }
            return

        if run.status in _AWAITING_STATUSES:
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
            yield self._awaiting_event(run)
            return

        # ------------------------------------------------------------------
        # 跨进程执行闸门(评审 新发现①)
        # ------------------------------------------------------------------
        #
        # 进程内的 ``threading.Lock``(在 ``stream()`` 里拿)只挡得住同一
        # 个 uvicorn worker 进程内的并发。多 worker / 多副本部署时,两个
        # 进程可以同时执行同一个 run —— 同一个 thread_id → checkpoint
        # 互相覆盖 + 重复写 message + 重复落终态。
        #
        # 这里用 MySQL 层的 CAS 租约补上跨进程那一层(细节见
        # ``lumen_services/agents/exec_gate.py``)。
        lease = _ExecLeaseHandle(run_id, new_exec_owner())
        if not await self._acquire_exec_lease(lease):
            # 拿不到租约有两种可能:
            #   1. 别的进程正在执行这条 run → 409(语义跟进程内一致);
            #   2. 这条 run **刚刚**到了终态 / 中断点(在我们判断状态
            #      和 CAS 之间的那几毫秒里)→ 应当回放,而不是甩 409。
            # 第 2 种必须区分开,否则用户会看到"run 正在执行中"这种
            # 自相矛盾的提示,而且再也拿不到终态。
            #
            # **必须 expire**:同一 session 的 identity map 里还是刚读
            # 到的那个对象(旧 status),不 expire 的话这次"重新读"读到的
            # 还是几毫秒前的值 —— 竞态照样判不出来。
            self.db.expire(run)
            run = self.get_run(run_id, team_id=team_id)
            if run.status in _TERMINAL_STATUSES:
                yield {
                    "event": "run_done",
                    "data": self._snapshot(run),
                }
                return
            if run.status in _AWAITING_STATUSES:
                yield self._awaiting_event(run)
                return
            raise RunBusyError(
                f"run {run_id} 正在执行中(其它进程持有执行租约)"
                " —— 请稍后重试"
            )

        # 租约的释放跟"持有权移交"走:客户端断线时主线程**不能**提前
        # 释放(图还在后台线程里跑)—— 跟进程内锁的 handoff 一个道理。
        try:
            async for event in self._execute_graph(
                run, spec, trace_id, handle=handle, lease=lease
            ):
                yield event
        finally:
            lease.release()

    def _awaiting_event(self, run: AgentRun) -> Dict[str, Any]:
        """构造"等审批"的回放事件(不推进图)。"""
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
        return {
            "event": "interrupt",
            "data": {
                "run_id": run.id,
                "phase": phase,
                "payload": payload,
            },
        }

    async def _acquire_exec_lease(self, lease: _ExecLeaseHandle) -> bool:
        """拿跨进程执行租约(带等待)。

        **等待语义跟进程内锁一致**:第二个订阅者等第一个跑完,然后回放
        终态 —— 而不是立刻 409。区别只在于"第一个"可能在另一个进程里,
        所以这里只能轮询 MySQL。

        轮询走**独立的短命 session**:请求级 session 不是线程安全的,
        而 ``asyncio.to_thread`` 里用它会跟事件循环线程抢同一条连接。
        """
        timeout = self._lock_timeout()
        deadline = time.monotonic() + timeout
        delay = _EXEC_LEASE_POLL_MIN
        while True:
            def _try() -> bool:
                from lumen_core.database import SessionLocal

                db = SessionLocal()
                try:
                    return acquire_exec_lease(db, lease.run_id, lease.owner)
                finally:
                    db.close()

            try:
                acquired = await asyncio.to_thread(_try)
            except Exception as exc:  # noqa: BLE001
                # DB 层面的问题(连接断了 / 表结构没跟上)—— 闸门失效时
                # **不能**放行:宁可 409 也不冒"两个进程同时跑"的风险。
                logger.warning(
                    "acquire exec lease for run %s failed: %s",
                    lease.run_id, exc,
                )
                return False
            if acquired:
                return True
            if time.monotonic() >= deadline:
                return False
            await asyncio.sleep(delay)
            delay = min(delay * 2, _EXEC_LEASE_POLL_MAX)

    async def _execute_graph(
        self,
        run: AgentRun,
        spec: Dict[str, Any],
        trace_id: str,
        handle: Optional[_RunLockHandle] = None,
        lease: Optional[_ExecLeaseHandle] = None,
    ) -> AsyncIterator[Dict[str, Any]]:
        """真正推进图的部分(跨进程租约已经拿到)。"""
        # 纯值快照 —— 后台线程只认纯值,不碰 ORM 对象(跨线程读 ORM 属性
        # 会触发 lazy refresh SELECT → InterfaceError)。
        run_id = int(run.id)
        try:
            saver = self._checkpointer()
        except CheckpointUnavailableError as exc:
            yield {"event": "error", "data": {"error": str(exc)}}
            return

        graph = build_team_graph(
            checkpointer=saver,
            enable_hil=self._hil_enabled(spec),
        )

        # 判定"全新启动 / 从 checkpoint 续跑 / 已跑完回放"。
        # ``get_state`` 只读 checkpointer(PG),不碰 MySQL —— 所以这里
        # 用不带 db 的 config,免得请求级 session 被带到别的线程。
        try:
            state = await asyncio.to_thread(
                graph.get_state, self._checkpoint_config(spec)
            )
        except Exception as exc:  # noqa: BLE001
            # PG 挂了 → 503(不是 500)
            if _is_pg_error(exc):
                raise _pg_unavailable(exc) from exc
            raise
        if state.next:
            graph_input: Any = None  # 从 checkpoint 续跑
        elif state.values:
            # 图已经跑完但 run 记录没更新(比如进程在 persist 之后崩了)
            # —— 用 checkpoint 里的 state 补齐 run 记录,别重跑。
            snapshot = self._mark_completed(run, state.values, state.config)
            yield {"event": "run_done", "data": snapshot}
            return
        else:
            graph_input = self._initial_state(spec)

        queue: "asyncio.Queue[Tuple[str, Any]]" = asyncio.Queue()
        loop = asyncio.get_running_loop()
        # 事件循环已经关掉(客户端早断了)之后就别再推了 —— 推不动还推
        # 只会抛异常。状态落地不依赖 SSE,所以图照跑不误。
        loop_alive = True

        def _emit(kind: str, payload: Any) -> None:
            nonlocal loop_alive
            if not loop_alive:
                return
            try:
                loop.call_soon_threadsafe(queue.put_nowait, (kind, payload))
            except RuntimeError:
                # 事件循环已关闭(请求结束 / 测试里每个请求一个新 loop)
                loop_alive = False

        def _drive_graph() -> None:
            """在独立线程里跑同步的图(同步 saver 只能这么用)。

            **这个线程自己开 DB session**。之前 config 里塞的是请求级
            session,而 SQLAlchemy Session **不是线程安全的** —— 后台
            线程用它写 message 时,事件循环线程可能同时在用同一条 MySQL
            连接,包会交错,服务端直接 ``Packet sequence number wrong``
            掐掉连接。``expire_on_commit=True`` 还会让主线程读 ORM
            属性时触发跨线程的 lazy refresh SELECT,同样炸。

            **终态也在这里落**:客户端可能在图跑完之前就断线,主线程
            的 async generator 被关闭 → 终态永远写不进去 → run 永远停在
            running。终态跟着图的执行走,与 SSE 连不连得上无关。
            """
            db = SessionLocal()
            finalized = False
            last_heartbeat = 0.0
            try:
                worker_config = self._graph_config(spec, trace_id, db=db)
                for chunk in graph.stream(
                    graph_input, config=worker_config, stream_mode="debug"
                ):
                    _emit("chunk", chunk)
                    # 进度心跳:图每推进一个节点就推一次 ``updated_at``。
                    # 兜底 reaper 靠这列判断"这条 run 还有没有人管"——
                    # 进程死了就没人再心跳,reaper 才能把它收敛掉。
                    # 节流到 ``_HEARTBEAT_MIN_INTERVAL`` 一次,免得节点多
                    # 的时候把 MySQL 打满。
                    now = time.monotonic()
                    if now - last_heartbeat >= _HEARTBEAT_MIN_INTERVAL:
                        if _is_node_progress(chunk):
                            last_heartbeat = now
                            touch_run(run_id)
                final_state = graph.get_state(worker_config)
                # 中-8:``finalized`` 必须在 ``_finalize_run`` **返回之后**
                # 才置位 —— 收尾那步(跟 assistant message 同一个事务)
                # 抛异常时,run 还没落终态,必须走失败路径。放在前面的话
                # 收尾一炸 run 就永远停在 running,只能等兜底 reaper。
                final = self._finalize_run(db, run_id, final_state)
                finalized = True
                _emit("final", final)
            except BaseException as exc:  # noqa: BLE001
                logger.exception("AgentRun %s execution failed", run_id)
                # PG 掉了 → 换成 503 语义的错误,别让前端看到裸的
                # "OperationalError: connection refused"。
                if _is_pg_error(exc):
                    exc = _pg_unavailable(exc)
                if not finalized:
                    self._mark_failed_by_id(db, run_id, exc)
                _emit("error", exc)
            finally:
                try:
                    db.close()
                except Exception:  # noqa: BLE001
                    pass
                # 锁的持有权在启动前就移交给本线程了 —— 跑完(成功/
                # 失败/异常)都由这里释放,客户端断线也不会提前放锁。
                if handle is not None:
                    handle.release_by_worker()
                # 跨进程执行租约同理(评审 新发现①):客户端断线时图还在
                # 跑,租约不能提前放 —— 否则别的进程能并发执行同一个 run。
                if lease is not None:
                    lease.release_by_worker()

        if handle is not None:
            # **必须在 Thread.start() 之前**移交 —— 移交之后主线程的
            # release() 就是 no-op,断线不会把锁提前放掉。
            handle.handoff_to_worker()
        if lease is not None:
            # 跨进程租约同样在启动前移交(理由同上)。
            lease.handoff_to_worker()
        thread = threading.Thread(
            target=_drive_graph, name=f"team-run-{run_id}", daemon=True
        )
        try:
            thread.start()
        except BaseException:
            # 线程没起来 → 后台线程不会来释放锁,主线程代劳。
            if handle is not None:
                handle.release_by_worker()
            if lease is not None:
                lease.release_by_worker()
            raise

        # ``run_started`` 放在线程启动**之后**发:客户端在收到这条事件
        # 之后立刻断线的话,图已经在跑了(终态会落),而不是"收到
        # run_started 但图压根没启动" → run 永远停在 running。
        yield {
            "event": "run_started",
            "data": {
                "run_id": run.id,
                "thread_id": run.thread_id,
                "status": run.status,
                "conversation_id": run.conversation_id,
            },
        }

        while True:
            kind, payload = await queue.get()
            if kind == "chunk":
                event = self._node_event(payload, trace_id)
                if event is not None:
                    yield event
            elif kind == "final":
                final = payload or {}
                interrupt_payload = final.get("interrupt_payload")
                if interrupt_payload is not None:
                    yield {
                        "event": "interrupt",
                        "data": {
                            "run_id": run_id,
                            "phase": final.get("phase") or "plan",
                            "payload": interrupt_payload,
                        },
                    }
                else:
                    yield {"event": "run_done", "data": final.get("snapshot") or {}}
                return
            else:  # error
                # 变量名用 ``err`` 而不是 ``exc`` —— ``exc`` 在上面的
                # ``except ... as exc`` 里已经绑过,类型检查器会把这里的
                # 赋值当成"在 except 块外给 except 变量赋值"。
                err = payload
                logger.exception("AgentRun %s execution failed", run_id, exc_info=err)
                yield {
                    "event": "error",
                    "data": {
                        "error": f"{type(err).__name__}: {err}",
                        "run_id": run_id,
                    },
                }
                return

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

    async def ensure_checkpointer_healthy(self) -> None:
        """PG 不可用时抛 503 语义的异常(fail closed)。

        **为什么必须有这一步**:``CheckpointerService.get()`` 建连接池时
        用的是 ``open=None``(后台建连接,不报错),``PostgresSaver.__init__``
        也不连库 —— 所以 PG 真挂了,``get()`` 照样返回一个"看起来正常"的
        saver,直到**第一次真查询**才炸 ``psycopg.OperationalError``。
        那个异常不是 ``TeamRunError`` → 冒到 FastAPI 就是 **500**,
        而不是 503(前端分不清"依赖挂了,稍后重试"和"服务端 bug")。

        ``CheckpointerService.health()`` 是真的 ``SELECT 1`` 往返
        (TCP + auth + 服务在跑,三样都过才算健康),所以它能反映
        PG 是不是真的在跑。

        **为什么在 API 层、建 StreamingResponse 之前调**:SSE 一旦返回
        200,后面的错误只能塞进流里,HTTP 状态码改不了了 —— 前端只会
        看到"流里有个 error 帧",分不清"PG 挂了"和"这个 run 跑失败了"。
        """
        if not settings.LANGGRAPH_CHECKPOINT_ENABLED:
            raise CheckpointUnavailableError(
                "checkpoint 服务未启用(LANGGRAPH_CHECKPOINT_ENABLED=false)"
            )
        healthy = await asyncio.to_thread(CheckpointerService.health)
        if not healthy:
            raise CheckpointUnavailableError(
                "checkpoint 服务(PG)不可用 —— 请稍后重试"
            )

    def is_run_busy(self, run_id: int) -> bool:
        """这个 run 当前**正在被执行**(某个订阅者持有执行锁)。

        非阻塞探测 —— 用来在 API 层提前判 409。真正的判定仍在
        ``stream()`` 里(拿不到锁会等 ``AGENT_TEAM_RUN_LOCK_TIMEOUT``,
        超时抛 ``RunBusyError``);这里是"早点告诉前端"的优化。
        """
        with _RUN_LOCKS_GUARD:
            entry = _RUN_LOCKS.get(run_id)
        return bool(entry is not None and entry[0].locked())

    @staticmethod
    def _lock_timeout() -> float:
        """等执行锁的最长秒数(0 = 不等,试一次拿不到就 409)。"""
        return float(settings.AGENT_TEAM_RUN_LOCK_TIMEOUT or 0)

    @staticmethod
    def _run_spec(run: AgentRun) -> Dict[str, Any]:
        """把 ORM run 拍成**纯值**快照 —— 后台线程只认这个。

        ORM 对象**不能跨线程读**:``expire_on_commit=True`` 会让属性在
        commit 之后过期,任何一次读取都触发 lazy refresh SELECT,而那条
        SELECT 走的是请求级 session 的连接 —— 在另一个线程上发,直接
        ``InterfaceError: Packet sequence number wrong``。
        """
        return {
            "id": run.id,
            "team_id": run.team_id,
            "tenant_id": run.tenant_id,
            "user_id": run.user_id,
            "conversation_id": run.conversation_id,
            "thread_id": run.thread_id,
            "checkpoint_ns": run.checkpoint_ns or "",
            "msg_metadata": dict(run.msg_metadata or {}),
            "created_at": run.created_at,
        }

    @staticmethod
    def _snapshot(run: AgentRun) -> Dict[str, Any]:
        """run 的对外快照(``run_done`` 事件的数据体)。"""
        return {
            "run_id": run.id,
            "status": run.status,
            "final_answer": run.final_answer,
            "conversation_id": run.conversation_id,
            "latency_ms": run.latency_ms or 0,
        }

    def _checkpoint_config(self, spec: Dict[str, Any]) -> Dict[str, Any]:
        """给 checkpointer 直查用的 config(不带 db session)。"""
        return {
            "configurable": {
                "thread_id": spec["thread_id"],
                # LangGraph 1.2 顶层图 checkpoint_ns 恒为 "" —— 这里必须
                # 跟写入时一致,否则 list/get 查不到。
                "checkpoint_ns": spec["checkpoint_ns"],
            }
        }

    def _graph_config(
        self, spec: Dict[str, Any], trace_id: str, db: Session
    ) -> Dict[str, Any]:
        """给 graph.stream 用的 config(含 db session + trace)。

        ``db`` 必须是**调用线程自己的** session —— 图的节点全都用它读
        写 MySQL,跨线程共用一条连接会炸。
        """
        config = self._checkpoint_config(spec)
        config["configurable"].update(
            {
                "db": db,
                "trace_id": trace_id,
                "root_call_id": trace_id,
                # 中-8 根因:托管 run 的图**不在 persist 节点里 commit**
                # assistant message —— 那个事务留给 ``_finalize_run``,
                # 跟 run 的终态(状态 / final_answer / latency_ms)一起
                # 提交。两次独立提交之间进程一挂,就会留下「对话里有
                # 回答、run 却还是 running」的半截状态。
                "defer_commit": True,
            }
        )
        return config

    def _hil_enabled(self, spec: Dict[str, Any]) -> bool:
        """这次 run 要不要开 HiTL 中断(默认开)。

        checkpointer 与 HiTL 是**两件事**:关掉 HiTL 图不会中断,但
        checkpoint 照样写(持久化 / 时间旅行 / 崩溃恢复都还在)。
        """
        request = (spec.get("msg_metadata") or {}).get("request") or {}
        return bool(request.get("enable_hil", True))

    def _initial_state(self, spec: Dict[str, Any]) -> Dict[str, Any]:
        """run 的初始图状态(从 ``msg_metadata.request`` 取回用户输入)。"""
        request = (spec.get("msg_metadata") or {}).get("request") or {}
        return {
            "team_id": spec["team_id"],
            "tenant_id": spec["tenant_id"],
            "user_id": spec["user_id"],
            "user_message": request.get("user_message") or "",
            "request_conversation_id": spec["conversation_id"],
            "request_member_ids": request.get("member_ids"),
            "request_route_policy": request.get("route_policy"),
            "run_id": spec["id"],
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

    def _apply_awaiting(
        self,
        run: AgentRun,
        phase: str,
        payload: Dict[str, Any],
        config: Optional[Dict[str, Any]] = None,
    ) -> Dict[str, Any]:
        """把"等审批"写进 run 对象(**不 commit**)—— 返回对外快照。"""
        run.status = (
            AgentRunStatus.AWAITING_PLAN
            if phase == "plan"
            else AgentRunStatus.AWAITING_RESULT
        )
        run.interrupt_payload = payload
        run.awaiting_since_at = datetime.utcnow()
        # HiTL 中断 = 这一轮执行结束,图停在中断点等人审批。
        # 跨进程执行租约必须在这里释放(评审 新发现①)—— 否则用户
        # resume 之后重新订阅流时,新订阅者拿不到租约(409),永远续跑不了。
        run.exec_owner = None
        if config:
            run.latest_checkpoint_id = (
                (config.get("configurable") or {}).get("checkpoint_id")
            )
        return self._snapshot(run)

    def _apply_completion(
        self,
        run: AgentRun,
        values: Dict[str, Any],
        config: Optional[Dict[str, Any]] = None,
    ) -> Dict[str, Any]:
        """把"跑完"写进 run 对象(**不 commit**)—— 返回对外快照。"""
        values = values or {}
        run.status = AgentRunStatus.COMPLETED
        run.final_answer = values.get("final_answer")
        run.awaiting_since_at = None
        # 终态:审批面板不该再出现(中-5)。
        clear_interrupt_payload(run)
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
        # 终态:跨进程执行租约必须释放(评审 新发现①)—— 终态的 run
        # 不该再显示"有人在执行"。
        run.exec_owner = None
        started_at = run.created_at or datetime.utcnow()
        run.latency_ms = int(
            (datetime.utcnow() - started_at).total_seconds() * 1000
        )
        return self._snapshot(run)

    def _mark_completed(
        self,
        run: AgentRun,
        values: Dict[str, Any],
        config: Optional[Dict[str, Any]] = None,
    ) -> Dict[str, Any]:
        """跑完(**请求线程**里用,自带 commit)。

        只有"图已经跑完但 run 记录没更新"那条路径用它 —— 那时候还没
        起后台线程,请求线程自己落终态没问题。正常执行路径的终态由
        后台线程的 ``_finalize_run`` 落(客户端断线也要落)。
        """
        snapshot = self._apply_completion(run, values, config)
        # 中-8:补写缺失的 assistant message(跟终态同一个事务)。
        self._ensure_assistant_message(run, values)
        self.db.commit()
        self._inc_run_metric("completed", snapshot["latency_ms"])
        return snapshot

    def _ensure_assistant_message(
        self, run: AgentRun, values: Dict[str, Any]
    ) -> None:
        """补写缺失的 assistant message(崩溃恢复路径专用,**不 commit**)。

        中-8 根因修完之后的残留窗口:``persist`` 节点只 flush 不 commit,
        真正的 commit 在 ``_finalize_run``(跟 run 终态同一个事务)。进程
        在这两步之间被 kill → assistant message 没落库,但 LangGraph
        checkpoint 里已经有完整结果 → 恢复路径会把这条 run 标成
        completed。**不补写就是「run 说完成、对话里没回答」** —— 跟修
        之前的不一致是同一类,只是方向反了。

        幂等:已经有 assistant message 就什么都不做(恢复路径可能被触发
        多次 —— 两个订阅者同时重连)。
        """
        from lumen_models.chat import Message
        from lumen_services.agents.state_graph import write_assistant_message

        values = values or {}
        final_answer = values.get("final_answer")
        if not final_answer:
            return
        existing = (
            self.db.query(Message.id)
            .filter(Message.run_id == run.id, Message.role == "assistant")
            .first()
        )
        if existing is not None:
            return
        conversation_id = values.get("conversation_id") or run.conversation_id
        if not conversation_id:
            return
        write_assistant_message(
            self.db,
            conversation_id=int(conversation_id),
            final_answer=final_answer,
            worker_outputs=list(values.get("worker_outputs") or []),
            policy=values.get("policy"),
            manager_reasoning=values.get("manager_reasoning"),
            run_id=run.id,
            # 跟 run 终态同一个事务 —— 由 ``_mark_completed`` 提交。
            commit=False,
        )

    def _finalize_run(
        self, db: Session, run_id: int, final_state: Any
    ) -> Dict[str, Any]:
        """在**后台线程自己的 session** 里给 run 落终态。

        为什么必须在这一层做(而不是主线程收到 final 事件后做):
        客户端可能在图跑完之前就断线 —— 主线程的 async generator 被
        关闭,终态就永远写不进去,run **永远停在 running**(详情页一直
        转圈)。终态落地跟着图的执行走,与 SSE 连不连得上无关。

        返回给 SSE 用的结构::

            {"status": ..., "snapshot": {...}, "phase": ..., "interrupt_payload": ...}

        ``interrupt_payload`` 非空 = 图停在 HiTL 中断点,否则是跑完。
        """
        run = db.query(AgentRun).filter(AgentRun.id == run_id).first()
        if run is None:
            logger.warning("AgentRun %s vanished before finalization", run_id)
            return {"status": "missing", "snapshot": {}, "phase": None,
                    "interrupt_payload": None}

        if final_state.next:
            phase = _INTERRUPT_PHASE_BY_NODE.get(final_state.next[0], "plan")
            payload = self._build_interrupt_payload(phase, final_state.values)
            snapshot = self._apply_awaiting(
                run, phase, payload, final_state.config
            )
            db.commit()
            _inc_interrupt_metric(phase)
            return {
                "status": "awaiting",
                "snapshot": snapshot,
                "phase": phase,
                "interrupt_payload": payload,
            }

        snapshot = self._apply_completion(
            run, final_state.values, final_state.config
        )
        # **这个 commit 同时带上 assistant message**(中-8):图的
        # ``persist`` 节点只 flush 不提交,assistant message 一直挂在
        # 这个 session 的事务里 —— 跟 run 终态一起落库,中间挂掉就整体
        # 回滚(不会留下"对话里有回答、run 还是 running"的半截状态)。
        db.commit()
        self._inc_run_metric("completed", snapshot["latency_ms"])
        return {
            "status": "completed",
            "snapshot": snapshot,
            "phase": None,
            "interrupt_payload": None,
        }

    def _mark_failed_by_id(
        self, db: Session, run_id: int, exc: BaseException
    ) -> None:
        """失败落库(**后台线程**里用,session 是线程私有的)。

        **先 rollback**:图是在这个 session 上跑的,节点里 flush 失败
        (FK 冲突 / 连接断了)之后 session 会进入 "pending rollback" 状态
        —— 之后任何查询都直接抛 ``PendingRollbackError``。不先 rollback
        的话,**连 run 行都读不到**,run 就永远停在 running(而且这条
        失败路径本身也静默失败了)。
        """
        try:
            db.rollback()
        except Exception:  # noqa: BLE001
            # rollback 都失败(连接已经断了)—— 下面再兜一层
            logger.debug("rollback before marking run failed failed",
                         exc_info=True)
        try:
            run = db.query(AgentRun).filter(AgentRun.id == run_id).first()
            if run is None:
                return
            run.status = AgentRunStatus.FAILED
            run.error_message = f"{type(exc).__name__}: {exc}"
            run.awaiting_since_at = None
            # 终态:释放跨进程执行租约(评审 新发现①)。
            run.exec_owner = None
            # 失败路径也要记耗时(评审 低-1):不记的话
            # ``team_run_duration_seconds{status="errored"}`` 观察到的全是
            # 0,平均值失真、p95 更失真。
            #
            # ``created_at`` 是 MySQL ``NOW()`` 写的(server 时区 UTC),
            # 所以配对的是 ``utcnow()`` 而不是 ``now()`` —— 后者是本地
            # 时区(UTC+8),差 8 小时。
            started_at = run.created_at or datetime.utcnow()
            run.latency_ms = int(
                (datetime.utcnow() - started_at).total_seconds() * 1000
            )
            # 终态:审批面板不该再出现(中-5)。
            clear_interrupt_payload(run)
            # 中-8:把"没有回答"的 user message 一起清掉 —— 跟状态
            # 落在同一个事务里,失败在数据上是干净的。
            drop_orphan_user_message(db, run_id)
            snapshot = self._snapshot(run)
            db.commit()
        except Exception:  # noqa: BLE001
            logger.exception(
                "AgentRun %s failed and could not be marked failed", run_id
            )
            return
        self._inc_run_metric("errored", snapshot["latency_ms"])

    def _inc_started_metric(self) -> None:
        """M39 T1.17 指标:run **启动**计数(建出记录时打一次)。

        2026-12-18 修语义(评审 低-1):原来没有"启动"这个打点,只有
        终态打点 —— ``team_run_started_total`` 名字叫 started,实际数
        的是终态数,还在跑的 run 一个都不计。启动计数挪到
        ``team_run_finished_total``(终态),这里补上真正的启动打点。
        """
        try:
            from lumen_core.metrics import team_run_started_total

            team_run_started_total.labels(status="running").inc()
        except Exception:  # noqa: BLE001
            # 指标失败不能影响主流程
            logger.debug("team run started metric failed", exc_info=True)

    def _inc_run_metric(self, status: str, latency_ms: int) -> None:
        """M39 T1.17 指标:run **终态**计数 + 耗时分布。

        2026-12-18:终态计数从 ``team_run_started_total`` 挪到
        ``team_run_finished_total``(见 ``_inc_started_metric`` 的说明)。
        """
        try:
            from lumen_core.metrics import (
                team_run_duration_seconds,
                team_run_finished_total,
            )

            team_run_finished_total.labels(status=status).inc()
            team_run_duration_seconds.labels(status=status).observe(
                max(latency_ms, 0) / 1000.0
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


def _redact_checkpoint_state(value: Any) -> Any:
    """递归替换 checkpoint state 里的敏感字段(见 ``_REDACT_KEYS``)。

    命中的 key 整个替换成 ``<redacted>``;其余结构原样保留(时间旅行
    面板要看的就是结构)。非 dict / list 的值直接返回。
    """
    if isinstance(value, dict):
        out: Dict[str, Any] = {}
        for key, val in value.items():
            if key in _REDACT_KEYS:
                out[key] = _REDACTED
            else:
                out[key] = _redact_checkpoint_state(val)
        return out
    if isinstance(value, list):
        return [_redact_checkpoint_state(item) for item in value]
    return value
