from fastapi import APIRouter, Depends, HTTPException, Query
from sqlalchemy.orm import Session
from typing import List, Optional
from lumen_core.database import get_db
from lumen_api.v1.auth import get_current_user
from lumen_models.user import User
from lumen_models.chat import Conversation
from lumen_models.agent import Agent
from lumen_models.memory_block import MemoryBlockType, MemoryScope
from lumen_services.memory_service import MemoryService
from lumen_services.memory_blocks import MemoryBlockStore, MemoryBlockView
from lumen_services.memory_hygiene import SOURCE_API
from lumen_schemas.common import SingleResponse
from lumen_schemas.memory import MemoryMessage, MemoryWriteResponse
from lumen_schemas.memory_blocks import (
    MemoryBlockInvalidateRequest,
    MemoryBlockRead,
    MemoryBlockSearchHit,
    MemoryBlockSearchResponse,
    MemoryBlockWriteRequest,
)

router = APIRouter(prefix="/memory", tags=["memory"])


def verify_conversation(conversation_id: int, current_user: User, db: Session):
    """Verify that the conversation belongs to the current user and tenant."""
    conv = db.query(Conversation).filter(
        Conversation.id == conversation_id,
        Conversation.user_id == current_user.id,
        Conversation.tenant_id == current_user.tenant_id
    ).first()
    if not conv:
        raise HTTPException(status_code=404, detail="Conversation not found")
    return conv


@router.get("/conversations/{conversation_id}", response_model=SingleResponse[List[MemoryMessage]])
async def get_conversation_memory(
    conversation_id: int,
    limit: int = Query(50, ge=1, le=500),
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db)
):
    """Get memory history for a conversation"""
    verify_conversation(conversation_id, current_user, db)
    try:
        service = MemoryService()
        history = service.get_conversation_memory(
            db, conversation_id, current_user.tenant_id, limit
        )
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Failed to get memory history: {str(e)}")
    return SingleResponse(data=[MemoryMessage(**h) for h in history])


@router.post("/conversations/{conversation_id}/messages", response_model=SingleResponse[MemoryWriteResponse])
async def add_memory_message(
    conversation_id: int,
    message: MemoryMessage,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db)
):
    """Add a message to conversation memory"""
    verify_conversation(conversation_id, current_user, db)
    try:
        service = MemoryService()
        service.add_conversation_memory(
            db,
            conversation_id,
            current_user.tenant_id,
            message.role,
            message.content,
            message.metadata
        )
        # Also add to global memory (M15: thread the conv id so the
        # global context UI can distinguish "this row is from the
        # currently selected conv" from "it came from elsewhere").
        service.add_global_memory(
            db,
            current_user.tenant_id,
            message.role,
            message.content,
            message.metadata,
            conversation_id=conversation_id,
        )
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Failed to add memory message: {str(e)}")
    # M40.1: 强类型 MemoryWriteResponse 替代裸 dict,OpenAPI 暴露 status 字段,
    # 前端 codegen 直接拿 type 而不是从 SingleResponse.data: {status: "added"} 抠。
    return SingleResponse(data=MemoryWriteResponse(status="added"))


@router.get("/conversations/{conversation_id}/search", response_model=SingleResponse[List[MemoryMessage]])
async def search_conversation_memory(
    conversation_id: int,
    query_text: str = Query(..., min_length=1),
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db)
):
    """Search memory for a conversation"""
    verify_conversation(conversation_id, current_user, db)
    try:
        service = MemoryService()
        results = service.search_conversation_memory(
            db, conversation_id, current_user.tenant_id, query_text
        )
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Failed to search memory: {str(e)}")
    return SingleResponse(data=[MemoryMessage(**r) for r in results])


@router.delete("/conversations/{conversation_id}", response_model=SingleResponse[MemoryWriteResponse])
async def clear_conversation_memory(
    conversation_id: int,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db)
):
    """Clear memory for a conversation"""
    verify_conversation(conversation_id, current_user, db)
    try:
        service = MemoryService()
        service.clear_conversation_memory(db, conversation_id, current_user.tenant_id)
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Failed to clear memory: {str(e)}")
    # M40.1: 同上,MemoryWriteResponse(status="cleared") 替代裸 dict。
    return SingleResponse(data=MemoryWriteResponse(status="cleared"))


@router.get("/global", response_model=SingleResponse[List[MemoryMessage]])
async def get_global_context(
    query_text: Optional[str] = None,
    limit: int = Query(100, ge=1, le=1000),
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db)
):
    """Get global agent context/memory"""
    try:
        service = MemoryService()
        if query_text:
            context = service.search_global_memory(db, current_user.tenant_id, query_text)
        else:
            context = service.get_global_memory(db, current_user.tenant_id, limit)
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Failed to get global context: {str(e)}")
    return SingleResponse(data=[MemoryMessage(**c) for c in context])


@router.delete("/global", response_model=SingleResponse[MemoryWriteResponse])
async def clear_global_memory(
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db)
):
    """Clear global memory for the tenant"""
    try:
        service = MemoryService()
        service.clear_global_memory(db, current_user.tenant_id)
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Failed to clear global memory: {str(e)}")
    # M40.1: 同上,MemoryWriteResponse(status="cleared") 替代裸 dict。
    return SingleResponse(data=MemoryWriteResponse(status="cleared"))


# ---------------------------------------------------------------------------
# P2-1 分层记忆块
# ---------------------------------------------------------------------------


def resolve_scope(
    scope: str,
    scope_key: Optional[str],
    current_user: User,
    db: Session,
) -> tuple[str, str]:
    """校验 scope / scope_key 的归属,返回归一化后的 (scope, scope_key)。

    **scope 隔离是硬要求**(course lesson 09:跨 scope 检索没有显式过滤
    就是 scope 泄漏事故)。所以:

    - ``agent``      → scope_key 必须是本租户的 agent id
    - ``user``       → scope_key **强制**是当前用户 id(写别人的 = 403)
    - ``session``    → scope_key 必须是当前用户拥有的 conversation id
    - ``task_class`` → scope_key 是任务类名(租户内共享)

    Args:
        scope: 作用域名。
        scope_key: 作用域标识。
        current_user: 当前登录用户。
        db: 数据库会话。

    Returns:
        (scope, scope_key) 二元组。

    Raises:
        HTTPException: scope 非法(400)或归属不匹配(403 / 404)。
    """
    if scope not in MemoryScope.ALL:
        raise HTTPException(
            status_code=400,
            detail=f"Invalid scope '{scope}', expected one of {list(MemoryScope.ALL)}",
        )

    if scope == MemoryScope.USER:
        # 用户 scope 只能是自己 —— 不接受客户端指定别人的 user id。
        if scope_key is not None and str(scope_key) != str(current_user.id):
            raise HTTPException(
                status_code=403, detail="Cannot write to another user's memory scope"
            )
        return scope, str(current_user.id)

    if scope == MemoryScope.AGENT:
        try:
            agent_id = int(str(scope_key))
        except (TypeError, ValueError):
            raise HTTPException(status_code=400, detail="agent scope needs a numeric scope_key")
        agent = (
            db.query(Agent)
            .filter(Agent.id == agent_id, Agent.tenant_id == current_user.tenant_id)
            .first()
        )
        if not agent:
            raise HTTPException(status_code=404, detail="Agent not found")
        return scope, str(agent_id)

    if scope == MemoryScope.SESSION:
        try:
            conv_id = int(str(scope_key))
        except (TypeError, ValueError):
            raise HTTPException(status_code=400, detail="session scope needs a numeric scope_key")
        conv = (
            db.query(Conversation)
            .filter(
                Conversation.id == conv_id,
                Conversation.user_id == current_user.id,
                Conversation.tenant_id == current_user.tenant_id,
            )
            .first()
        )
        if not conv:
            raise HTTPException(status_code=404, detail="Conversation not found")
        return scope, str(conv_id)

    # task_class:scope_key 是任务类名,租户内共享。
    if not scope_key or not str(scope_key).strip():
        raise HTTPException(status_code=400, detail="task_class scope needs a scope_key")
    return scope, str(scope_key).strip()


def _to_read(block: MemoryBlockView) -> MemoryBlockRead:
    """视图 → 响应 schema。"""
    return MemoryBlockRead(
        id=block.id,
        scope=block.scope,
        scope_key=block.scope_key,
        block_type=block.block_type,
        label=block.label,
        content=block.content,
        description=block.description,
        limit_chars=block.limit_chars,
        version=block.version,
        superseded_by=block.superseded_by,
        invalidated_at=block.invalidated_at,
        invalidated_reason=block.invalidated_reason,
        session_id=block.session_id,
        turn_id=block.turn_id,
        source=block.source,
        content_ref=block.content_ref,
        importance=block.importance,
        created_at=block.created_at,
    )


@router.get("/blocks", response_model=SingleResponse[List[MemoryBlockRead]])
async def list_memory_blocks(
    scope: str = Query(..., description="agent / user / task_class / session"),
    scope_key: Optional[str] = Query(None),
    block_type: Optional[str] = Query(None, description="core / recall / archival"),
    include_inactive: bool = Query(True, description="是否含失效 / 被取代的旧版本"),
    limit: int = Query(200, ge=1, le=1000),
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """列出记忆块(管理 / 审计用)。

    ``scope=user`` 时 scope_key 强制为当前用户;``scope=agent`` 时可以
    不给 scope_key,列出本租户全部 agent 的记忆块。
    """
    if scope not in MemoryScope.ALL:
        raise HTTPException(
            status_code=400,
            detail=f"Invalid scope '{scope}', expected one of {list(MemoryScope.ALL)}",
        )
    if scope == MemoryScope.AGENT and scope_key is None:
        # agent scope 不指定具体 agent 时,按租户列全部。
        resolved_scope, resolved_key = scope, None
    else:
        resolved_scope, resolved_key = resolve_scope(
            scope, scope_key, current_user, db
        )
    try:
        blocks = MemoryBlockStore().list_blocks(
            db,
            tenant_id=current_user.tenant_id,
            scope=resolved_scope,
            scope_key=resolved_key,
            block_type=block_type,
            include_inactive=include_inactive,
            limit=limit,
        )
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Failed to list memory blocks: {str(e)}")
    return SingleResponse(data=[_to_read(b) for b in blocks])


@router.post("/blocks", response_model=SingleResponse[MemoryBlockRead])
async def write_memory_block(
    payload: MemoryBlockWriteRequest,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """写一条记忆。

    ``block_type="core"`` 是 **replace** 语义(同 label 的旧版本被取代,
    version +1);``recall`` / ``archival`` 是 **append** 语义。
    """
    resolved_scope, resolved_key = resolve_scope(
        payload.scope, payload.scope_key, current_user, db
    )
    if payload.block_type not in MemoryBlockType.ALL:
        raise HTTPException(
            status_code=400,
            detail=f"Invalid block_type '{payload.block_type}'",
        )
    store = MemoryBlockStore()
    # S2:``source`` 由服务端判定 —— 调用方**不能**自称写入者身份。
    #
    # 旧行为是原样透传 ``payload.source``,那等于让调用方自己挑信任
    # 级别(自称 "user" 就能混进用户级信任)。这里一律记 ``api``:
    # "这条记忆是有人通过 API 写进来的" —— 事实,不可伪造。
    try:
        if payload.block_type == MemoryBlockType.CORE:
            block = store.write_core(
                db,
                tenant_id=current_user.tenant_id,
                scope=resolved_scope,
                scope_key=resolved_key,
                label=payload.label,
                content=payload.content,
                description=payload.description,
                limit_chars=payload.limit_chars,
                source=SOURCE_API,
                session_id=payload.session_id,
                turn_id=payload.turn_id,
                content_ref=payload.content_ref,
                importance=payload.importance,
            )
        else:
            block = store.append(
                db,
                tenant_id=current_user.tenant_id,
                scope=resolved_scope,
                scope_key=resolved_key,
                block_type=payload.block_type,
                label=payload.label,
                content=payload.content,
                description=payload.description,
                source=SOURCE_API,
                session_id=payload.session_id,
                turn_id=payload.turn_id,
                content_ref=payload.content_ref,
                importance=payload.importance,
                limit_chars=payload.limit_chars,
            )
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Failed to write memory block: {str(e)}")
    return SingleResponse(data=_to_read(block))


@router.get("/blocks/search", response_model=SingleResponse[MemoryBlockSearchResponse])
async def search_memory_blocks(
    scope: str = Query(..., description="agent / user / task_class / session"),
    scope_key: str = Query(..., description="作用域标识(检索必须显式限定作用域)"),
    query: str = Query("", description="查询文本"),
    top_k: int = Query(5, ge=1, le=50),
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """在指定作用域内检索 recall / archival 记忆。

    **scope 必填** —— 没有"搜全部作用域"的入口(scope 泄漏防护)。
    返回的每条都带 ``block_id``(引用契约)。
    """
    resolved_scope, resolved_key = resolve_scope(
        scope, scope_key, current_user, db
    )
    try:
        hits = MemoryBlockStore().search(
            db,
            tenant_id=current_user.tenant_id,
            scope=resolved_scope,
            scope_key=resolved_key,
            query=query,
            top_k=top_k,
        )
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Failed to search memory blocks: {str(e)}")
    return SingleResponse(
        data=MemoryBlockSearchResponse(
            hits=[
                MemoryBlockSearchHit(
                    block_id=h.block_id,
                    score=h.score,
                    relevance=h.relevance,
                    importance=h.importance,
                    recency=h.recency,
                    block=_to_read(h.block),
                )
                for h in hits
            ],
            total=len(hits),
            citation_ids=[h.block_id for h in hits],
        )
    )


@router.post("/blocks/{block_id}/invalidate", response_model=SingleResponse[MemoryBlockRead])
async def invalidate_memory_block(
    block_id: int,
    payload: MemoryBlockInvalidateRequest,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """把一条记忆标记为失效 —— **不删行**(可审计)。

    课程 lesson 08 / 09:矛盾时 invalidate 而非 delete。
    """
    store = MemoryBlockStore()
    block = store.get(db, tenant_id=current_user.tenant_id, block_id=block_id)
    if block is None:
        raise HTTPException(status_code=404, detail="Memory block not found")
    try:
        ok = store.invalidate(
            db,
            tenant_id=current_user.tenant_id,
            block_id=block_id,
            reason=payload.reason,
        )
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Failed to invalidate memory block: {str(e)}")
    if not ok:
        raise HTTPException(status_code=409, detail="Memory block already invalidated")
    updated = store.get(db, tenant_id=current_user.tenant_id, block_id=block_id)
    return SingleResponse(data=_to_read(updated))  # type: ignore[arg-type]
