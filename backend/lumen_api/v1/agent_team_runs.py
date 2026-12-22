"""HTTP routes for the M39 ``/runs`` surface — persisted team runs + HiTL.

这一组 endpoint 是 M39 deprecation 后的**主路径**;``/agent-teams/{id}/chat``
与 ``/chat/stream`` 已在 sunset 日历上(2027-01-31),原因写在
``lumen_api/deprecation.py`` 的 registry 里。

    POST /agent-teams/{tid}/runs                        建 run 记录
    GET  /agent-teams/{tid}/runs                        run 列表
    GET  /agent-teams/{tid}/runs/{rid}                  run 详情
    GET  /agent-teams/{tid}/runs/{rid}/stream           SSE 执行流(主入口)
    POST /agent-teams/{tid}/runs/{rid}/resume           HiTL 决策
    GET  /agent-teams/{tid}/runs/{rid}/checkpoints      checkpoint 列表
    GET  /agent-teams/{tid}/runs/{rid}/checkpoints/{cid} 单 checkpoint

为什么 POST /runs 与 GET /runs/{rid}/stream 是两个 endpoint:HiTL 中断
之后前端要能**重新订阅**流(决策提交 → 再连一次 stream)。一个 SSE 连接
只干一件事,POST 回 JSON、stream 走 SSE。
"""
from __future__ import annotations

import json
import logging
from typing import Any, Dict, List, Optional

from fastapi import APIRouter, Depends, Header, HTTPException, Query, Response
from fastapi.responses import StreamingResponse
from sqlalchemy.orm import Session

from lumen_api.v1.agent_team import _verify_team
from lumen_api.v1.auth import get_current_user
from lumen_api.sse import SSE_HEADERS
from lumen_core.database import get_db
from lumen_models.agent_team_run import AgentRun, AgentRunStatus
from lumen_models.user import User
from lumen_schemas.agent_team_run import (
    AgentRunCreate,
    AgentRunResponse,
    AgentRunResumeRequest,
    CheckpointSummary,
)
from lumen_schemas.common import PaginatedResponse, SingleResponse
from lumen_services.agents.runner import (
    DEFAULT_CHECKPOINT_LIMIT,
    MAX_CHECKPOINT_LIMIT,
    CheckpointUnavailableError,
    RunBusyError,
    RunNotFoundError,
    TeamRunError,
    TeamRunner,
)

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/agent-teams", tags=["agent-teams"])


def _to_response(run: AgentRun) -> AgentRunResponse:
    """ORM AgentRun → wire 形状。``interrupt_payload`` 原样透传(JSON 列)。"""
    return AgentRunResponse(
        id=run.id,
        team_id=run.team_id,
        conversation_id=run.conversation_id,
        user_id=run.user_id,
        status=run.status,
        thread_id=run.thread_id,
        checkpoint_ns=run.checkpoint_ns or "",
        latest_checkpoint_id=run.latest_checkpoint_id,
        interrupt_payload=run.interrupt_payload,
        final_answer=run.final_answer,
        msg_metadata=run.msg_metadata,
        token_count=run.token_count or 0,
        latency_ms=run.latency_ms or 0,
        error_message=run.error_message,
        awaiting_since_at=run.awaiting_since_at,
        created_at=run.created_at,
        updated_at=run.updated_at,
    )


def _http_error(exc: TeamRunError) -> HTTPException:
    """facade 异常 → HTTPException(404 / 409 / 503 ...)。"""
    return HTTPException(status_code=exc.status_code, detail=str(exc))


# 幂等键长度上限 —— 对齐 ``agent_team_runs.client_run_id`` 的列宽
# (VARCHAR(128))。超长的 key 存不进去,直接 400 比让 DB 抛 1062 好。
_IDEMPOTENCY_KEY_MAX_LEN = 128


def _normalize_idempotency_key(raw: Optional[str]) -> Optional[str]:
    """规整 ``Idempotency-Key`` 头 → 存库的 key(没带就返回 None)。

    - ``None`` / 空串 / 纯空白 → 当作没带(不启用幂等);
    - 长度超上限 → 400(而不是等 DB 报 1062 Duplicate entry);
    - 前后空白去掉后再存(同一个 key 带不带空格应该算同一个)。
    """
    if raw is None:
        return None
    key = raw.strip()
    if not key:
        return None
    if len(key) > _IDEMPOTENCY_KEY_MAX_LEN:
        raise HTTPException(
            status_code=400,
            detail=(
                f"Idempotency-Key 过长(最多 {_IDEMPOTENCY_KEY_MAX_LEN} 字符)"
                " / Idempotency-Key too long"
            ),
        )
    return key


@router.post(
    "/{team_id}/runs",
    response_model=SingleResponse[AgentRunResponse],
    status_code=201,
    responses={
        200: {"description": "幂等重放:返回已存在的 run(Idempotent-Replay: true)"},
        409: {"description": "幂等键已被用于其它团队 / run 状态冲突"},
        503: {"description": "checkpointer(PG)不可用"},
    },
)
async def create_run(
    team_id: int,
    data: AgentRunCreate,
    response: Response,
    idempotency_key: Optional[str] = Header(
        None,
        alias="Idempotency-Key",
        description="客户端幂等键(同一租户内唯一)。重复提交返回已存在的 run。",
    ),
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """建一次团队 run 的记录,返回 ``run_id`` / ``thread_id`` / ``status``。

    **这一步不执行图** —— 执行在 ``GET /runs/{rid}/stream``。这样 HiTL
    之后前端能重新订阅流(一个 SSE 连接只干一件事)。

    **幂等键(``Idempotency-Key`` 头)**:客户端超时重试时,第一个请求其实
    已经在服务端建好了 run(只是响应没回来)。带着同一个 key 重发 →
    服务端**不新建 run、不新建对话**,直接返回原来那条,并在响应头里
    带上 ``Idempotent-Replay: true``(HTTP 状态 200 而不是 201)。

    **checkpointer 预检**:run 一建出来就会去写 checkpoint,PG 挂了还让
    建 run 只会留下一条永远 ``running`` 的僵尸记录 —— 所以建之前先探一次
    PG,不健康直接 503(fail closed,跟 ``/stream`` 同一套语义)。
    """
    runner = TeamRunner(
        db,
        current_user.tenant_id,
        current_user.id,
        is_superuser=bool(getattr(current_user, "is_superuser", False)),
    )

    client_run_id = _normalize_idempotency_key(idempotency_key)

    # checkpointer 预检:PG 不可用 → 503(不留僵尸 run)。
    try:
        await runner.ensure_checkpointer_healthy()
    except TeamRunError as exc:
        raise _http_error(exc)

    try:
        result = runner.start_idempotent(
            team_id=team_id,
            message=data.message,
            conversation_id=data.conversation_id,
            route_policy=data.route_policy,
            member_ids=data.member_ids,
            enable_hil=data.enable_hil,
            client_run_id=client_run_id,
        )
    except TeamRunError as exc:
        raise _http_error(exc)

    if result.replayed:
        # 重放不是「新建」→ 200 + Idempotent-Replay 头。
        response.status_code = 200
        response.headers["Idempotent-Replay"] = "true"
    return SingleResponse(data=_to_response(result.run))


@router.get(
    "/{team_id}/runs",
    response_model=PaginatedResponse[AgentRunResponse],
)
async def list_runs(
    team_id: int,
    page: int = Query(1, ge=1),
    page_size: int = Query(20, ge=1, le=100),
    status: Optional[str] = Query(None),
    include_archived: bool = Query(False),
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """列团队下的 run(倒序)。

    P2-6:默认不返回 retention 已归档的 run(``archived_at`` 非空,超过
    30 天保留窗口)。``include_archived=true`` 可以一并捞出来。

    **``status`` 取值校验**:非法值直接 400 —— 静默返回空列表 + total=0
    会让前端的分页器以为"这页没数据",而不是"参数写错了"。
    """
    if status is not None and status not in AgentRunStatus.ALL:
        raise HTTPException(
            status_code=400,
            detail=(
                f"status 取值非法: {status} —— "
                f"合法取值: {', '.join(AgentRunStatus.ALL)}"
            ),
        )
    _verify_team(team_id, current_user, db)
    runner = TeamRunner(
        db,
        current_user.tenant_id,
        current_user.id,
        is_superuser=bool(getattr(current_user, "is_superuser", False)),
    )
    rows, total = runner.list_runs(
        team_id, page=page, page_size=page_size, status=status,
        include_archived=include_archived,
    )
    return PaginatedResponse(
        data=[_to_response(r) for r in rows],
        total=total,
        page=page,
        page_size=page_size,
    )


@router.get(
    "/{team_id}/runs/{run_id}",
    response_model=SingleResponse[AgentRunResponse],
)
async def get_run(
    team_id: int,
    run_id: int,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """run 详情(含 HiTL payload)。前端轮询用这个拿最新状态。"""
    runner = TeamRunner(
        db,
        current_user.tenant_id,
        current_user.id,
        is_superuser=bool(getattr(current_user, "is_superuser", False)),
    )
    try:
        run = runner.get_run(run_id, team_id=team_id)
    except TeamRunError as exc:
        raise _http_error(exc)
    return SingleResponse(data=_to_response(run))


@router.get("/{team_id}/runs/{run_id}/stream")
async def stream_run(
    team_id: int,
    run_id: int,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """SSE 执行流 —— run 的主入口。

    事件:``run_started`` / ``node_start`` / ``node_end`` / ``interrupt`` /
    ``run_done`` / ``error``。

    中断(HiTL)时流会**正常关闭**(不是异常)—— 前端拿到 ``interrupt``
    事件后渲染审批控件,提交决策后重新订阅本端点续跑。

    **预检在建 StreamingResponse 之前**:SSE 一旦返回 200,后面的错误
    只能塞进流里当 ``error`` 帧,HTTP 状态码改不了了 —— 前端分不清
    「run 不存在」「PG 挂了」「这个 run 正在被别的订阅者执行」和
    「服务端 bug」。所以能提前判定的都在这里判掉:

    - run 不存在 / 不属于这个团队 → **404**
    - PG(checkpointer)不可用 → **503**(fail closed,不假装能跑)
    - run 正被别的订阅者执行 → **409**(同进程看锁,跨进程看 MySQL 租约)
    """
    runner = TeamRunner(
        db,
        current_user.tenant_id,
        current_user.id,
        is_superuser=bool(getattr(current_user, "is_superuser", False)),
    )

    try:
        # 404:run 不存在 / 跨团队(IDOR 一律 404,不泄露存在性)
        run = runner.get_run(run_id, team_id=team_id)
        # 503:PG 真的连不上(真 SELECT 1 往返,不是纯算术)
        await runner.ensure_checkpointer_healthy()
    except TeamRunError as exc:
        raise _http_error(exc)

    # 409:同一个 run 正在被执行 —— 第二个订阅者别进去干等。
    #
    # 两层都看:``is_run_busy`` 看**本进程**的锁(同进程重复订阅),
    # ``run.exec_owner`` 看**别的进程**持有的跨进程执行租约(评审
    # 新发现①)。少了后者,多 worker 部署时第二个订阅者会拿到 200 +
    # 一个 ``error`` 事件帧,前端分不清"正在执行"和"服务端故障"。
    if runner.is_run_busy(run_id) or run.exec_owner is not None:
        raise HTTPException(
            status_code=409,
            detail=(
                f"run {run_id} 正在执行中 —— 请稍后重试或订阅已有连接"
            ),
        )

    async def generate():
        try:
            async for event in runner.stream(run_id, team_id=team_id):
                data = event.get("data") or {}
                yield (
                    f"event: {event.get('event')}\n"
                    f"data: {json.dumps(data, ensure_ascii=False, default=str)}\n\n"
                )
        except RunNotFoundError as exc:
            yield (
                "event: error\n"
                f"data: {json.dumps({'error': str(exc)}, ensure_ascii=False)}\n\n"
            )
        except CheckpointUnavailableError as exc:
            yield (
                "event: error\n"
                f"data: {json.dumps({'error': str(exc)}, ensure_ascii=False)}\n\n"
            )
        except RunBusyError as exc:
            yield (
                "event: error\n"
                f"data: {json.dumps({'error': str(exc)}, ensure_ascii=False)}\n\n"
            )
        except Exception as exc:  # noqa: BLE001
            logger.exception("run %s stream failed", run_id)
            yield (
                "event: error\n"
                f"data: {json.dumps({'error': f'{type(exc).__name__}: {exc}'}, ensure_ascii=False)}\n\n"
            )

    return StreamingResponse(
        generate(),
        media_type="text/event-stream",
        headers=SSE_HEADERS,
    )


@router.post(
    "/{team_id}/runs/{run_id}/resume",
    response_model=SingleResponse[AgentRunResponse],
)
async def resume_run(
    team_id: int,
    run_id: int,
    data: AgentRunResumeRequest,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """提交 HiTL 决策,把 run 从"等待审批"放回 running。

    决策落到 ``AgentRun.interrupt_payload['decision']`` —— LangGraph 的
    静态中断不会把 resume 值交给节点,只能走 DB。

    返回后前端重新订阅 ``GET /runs/{rid}/stream`` 续跑。

    **checkpointer 预检(fail closed)**:resume 会把 run 放回 ``running``,
    而图的推进靠前端再连一次 ``GET /stream``(那里也会预检)。PG 挂了
    还放行 → run 永远停在 ``running``,等 reaper 兜底(默认 30 分钟)。
    所以这里先探一次 PG,不健康直接 503。

    **``reject`` 除外**:拒绝是纯 DB 写(把 run 置 ``cancelled``),根本
    不需要 PG —— 用户要能取消一个 run,哪怕 PG 正挂着。
    """
    runner = TeamRunner(
        db,
        current_user.tenant_id,
        current_user.id,
        is_superuser=bool(getattr(current_user, "is_superuser", False)),
    )
    if data.action != "reject":
        try:
            await runner.ensure_checkpointer_healthy()
        except TeamRunError as exc:
            raise _http_error(exc)
    try:
        run = runner.resume(
            run_id,
            data.action,
            data.payload,
            team_id=team_id,
        )
    except TeamRunError as exc:
        raise _http_error(exc)
    return SingleResponse(data=_to_response(run))


@router.get(
    "/{team_id}/runs/{run_id}/checkpoints",
    response_model=SingleResponse[List[CheckpointSummary]],
)
async def list_checkpoints(
    team_id: int,
    run_id: int,
    limit: int = Query(
        DEFAULT_CHECKPOINT_LIMIT,
        ge=1,
        le=MAX_CHECKPOINT_LIMIT,
        description="最多返回多少条 checkpoint(新 → 旧)。",
    ),
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """列 run 的 LangGraph checkpoint(新 → 旧)—— 时间旅行面板的数据源。

    **limit 有上限**:checkpointer 的 ``list`` 不带 limit 时会把每个
    checkpoint 的完整 blob(含整段对话)拉回内存再反序列化 —— 数据量
    O(n²),长 run 一次能拉回几十 MB。

    **PG 查询丢线程池**:``saver.list`` 是同步往返,直接在 async 端点里
    调会把事件循环堵死(这段时间所有请求都停摆)。
    """
    runner = TeamRunner(
        db,
        current_user.tenant_id,
        current_user.id,
        is_superuser=bool(getattr(current_user, "is_superuser", False)),
    )
    try:
        # 404 + team 归属校验(顺便把 run 传给下面,免掉重复查询)
        run = runner.get_run(run_id, team_id=team_id)
        items = await runner.list_checkpoints_async(run, limit=limit)
    except TeamRunError as exc:
        raise _http_error(exc)
    return SingleResponse(data=items)


@router.get(
    "/{team_id}/runs/{run_id}/checkpoints/{checkpoint_id}",
    response_model=SingleResponse[Dict[str, Any]],
)
async def get_checkpoint(
    team_id: int,
    run_id: int,
    checkpoint_id: str,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """单个 checkpoint 的完整内容(含 state 快照,**已脱敏**)。

    脱敏:state 里的 agent 系统提示词(``prompt_template`` /
    ``system_prompt``)和 KB 检索片段(``manager_kb_history_entry``)会被
    替换成 ``<redacted>`` —— 时间旅行面板看的是**结构**,不是 prompt
    原文(原样摊出来会让内部 prompt 变成公开 API 契约的一部分)。
    """
    runner = TeamRunner(
        db,
        current_user.tenant_id,
        current_user.id,
        is_superuser=bool(getattr(current_user, "is_superuser", False)),
    )
    try:
        run = runner.get_run(run_id, team_id=team_id)
        payload = runner.get_checkpoint(run, checkpoint_id)
    except TeamRunError as exc:
        raise _http_error(exc)
    return SingleResponse(data=payload)
