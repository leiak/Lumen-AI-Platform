"""Admin CRUD for /api/v1/external-apps — full lifecycle management
of external widget credentials.

Distinct from /external/* (the public, bearer-token routes). All
endpoints here require a logged-in user with appropriate RBAC
permission (default: admin role = is_superuser), and are tenant-scoped:
a user in tenant A cannot see / mutate apps in tenant B (404, not 403,
to avoid id enumeration).
"""
import secrets
from datetime import datetime, timedelta
from fastapi import APIRouter, Depends, HTTPException
from sqlalchemy import func
from sqlalchemy.orm import Session

from lumen_api.v1.auth import get_current_user
from lumen_core.database import get_db
from lumen_core.dynamic_cors import get_cors_cache
from lumen_core.security import get_password_hash
from lumen_models.agent import Agent
from lumen_models.agent_team import AgentTeam
from lumen_models.chat import Conversation
from lumen_models.external_app import ExternalApp, ExternalVisitor
from lumen_models.user import User
from lumen_schemas.common import PaginatedResponse, SingleResponse
from lumen_schemas.external_apps import (
    ExternalAppCreate, ExternalAppUpdate,
    ExternalAppResponse, ExternalAppCreated, ExternalAppUsage,
)
from lumen_services.external_auth_service import TOKEN_ISSUED_ACTION
from lumen_services.logging_service import AuditLog

router = APIRouter(prefix="/external-apps", tags=["external-apps"])


def _require_admin(u: User) -> None:
    """Admin gate for /external-apps/* endpoints.

    MVP uses the existing ``is_superuser`` flag. Once the RBAC table
    ships (see Role/Permission models in app/models/role.py), swap
    this to:
        from lumen_services.rbac_service import user_has_permission
        if not user_has_permission(u, "external_apps:manage"):
            raise HTTPException(403, "missing permission external_apps:manage")
    The contract is: superuser (admin role) has all permissions; viewer
    role gets only GET. This is what the role-mgmt UI already does for
    model_configs, so reuse the same role list when the RBAC upgrade
    lands.
    """
    if not getattr(u, "is_superuser", False):
        raise HTTPException(403, "missing permission external_apps:manage")


def _gen_app_key() -> str:
    return "lc_pub_" + secrets.token_hex(16)


def _validate_whitelist(
    db: Session,
    tenant_id: int,
    agent_ids: list[int],
    team_ids: list[int],
) -> None:
    """校验白名单里的 agent / team **都属于本租户**。

    **为什么**(2026-12-22 隔离审查发现):``allowed_agent_ids`` 之前是
    直接照抄请求体的 —— 租户 A 的管理员可以把**租户 B 的 agent id**
    填进白名单。于是:

    - 公开的 widget 会把 B 的 agent(名字 / 描述 / **KB 绑定**)吐给访客;
    - 访客还能直接跟 B 的 agent 对话 —— 回答落在 B 的知识库上。

    这是跨租户的数据泄漏面,而且**白名单是公开 widget 的唯一入口**。

    这里 fail closed:只要有一个 id 不属于本租户,整个请求 400 —— 不做
    "悄悄过滤掉非法 id"。半截生效的白名单更难排查(用户会以为配好了,
    结果某个 agent 没出现)。

    错误信息不回显"这个 id 存在但属于别的租户"还是"这个 id 不存在"
    —— 两者对外表现一致,避免 id 枚举。
    """
    if agent_ids:
        found = {
            i for (i,) in db.query(Agent.id).filter(
                Agent.id.in_(agent_ids),
                Agent.tenant_id == tenant_id,
            ).all()
        }
        missing = sorted(set(agent_ids) - found)
        if missing:
            raise HTTPException(
                400,
                "allowed_agent_ids 含无效或不属于当前租户的 agent id / "
                "contains invalid or foreign-tenant agent ids",
            )
    if team_ids:
        found = {
            i for (i,) in db.query(AgentTeam.id).filter(
                AgentTeam.id.in_(team_ids),
                AgentTeam.tenant_id == tenant_id,
            ).all()
        }
        missing = sorted(set(team_ids) - found)
        if missing:
            raise HTTPException(
                400,
                "allowed_team_ids 含无效或不属于当前租户的 team id / "
                "contains invalid or foreign-tenant team ids",
            )



def _gen_app_secret() -> str:
    return "sk_" + secrets.token_hex(32)


def _to_response(a: ExternalApp, agent_names: list, team_names: list) -> ExternalAppResponse:
    return ExternalAppResponse(
        id=a.id, tenant_id=a.tenant_id, name=a.name, app_key=a.app_key,
        allowed_origins=a.allowed_origins or [],
        allowed_agent_ids=a.allowed_agent_ids or [],
        allowed_team_ids=a.allowed_team_ids or [],
        scopes=a.scopes or "",
        rate_limit_per_min=a.rate_limit_per_min,
        is_active=a.is_active,
        description=a.description,
        created_by=a.created_by,
        last_used_at=a.last_used_at.isoformat() if a.last_used_at else None,
        created_at=a.created_at.isoformat() if a.created_at else "",
        updated_at=a.updated_at.isoformat() if a.updated_at else "",
        allowed_agent_names=agent_names,
        allowed_team_names=team_names,
    )


def _resolve_names(db: Session, app: ExternalApp) -> tuple[list, list]:
    """Resolve agent/team names for the allowed_*_ids on this app.

    Pydantic 2 silently drops joined columns on from_attributes=True
    (see MEMORY.md), so we MUST construct the response with these
    names explicitly. Returns (agent_names, team_names) as lists of str.
    """
    agent_names = (
        [n for (n,) in db.query(Agent.name).filter(Agent.id.in_(app.allowed_agent_ids or [])).all()]
        if app.allowed_agent_ids else []
    )
    team_names = (
        [n for (n,) in db.query(AgentTeam.name).filter(AgentTeam.id.in_(app.allowed_team_ids or [])).all()]
        if app.allowed_team_ids else []
    )
    return agent_names, team_names


@router.get("", response_model=PaginatedResponse[ExternalAppResponse])
async def list_apps(
    page: int = 1,
    page_size: int = 20,
    search: str | None = None,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    _require_admin(current_user)
    q = db.query(ExternalApp).filter(ExternalApp.tenant_id == current_user.tenant_id)
    if search:
        q = q.filter(ExternalApp.name.like(f"%{search}%"))
    total = q.count()
    rows = q.order_by(ExternalApp.created_at.desc()).offset((page - 1) * page_size).limit(page_size).all()
    # Resolve names in bulk to avoid N+1
    all_agent_ids = {i for r in rows for i in (r.allowed_agent_ids or [])}
    all_team_ids = {i for r in rows for i in (r.allowed_team_ids or [])}
    agent_name_map = {a.id: a.name for a in db.query(Agent).filter(Agent.id.in_(all_agent_ids)).all()} if all_agent_ids else {}
    team_name_map = {t.id: t.name for t in db.query(AgentTeam).filter(AgentTeam.id.in_(all_team_ids)).all()} if all_team_ids else {}
    out = [
        _to_response(r, [agent_name_map.get(i, str(i)) for i in (r.allowed_agent_ids or [])],
                              [team_name_map.get(i, str(i)) for i in (r.allowed_team_ids or [])])
        for r in rows
    ]
    return PaginatedResponse(data=out, total=total, page=page, page_size=page_size)


@router.post("", response_model=SingleResponse[ExternalAppCreated])
async def create_app(
    req: ExternalAppCreate,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    _require_admin(current_user)
    _validate_whitelist(
        db, current_user.tenant_id,
        req.allowed_agent_ids, req.allowed_team_ids,
    )
    key = _gen_app_key()
    secret_plain = _gen_app_secret()
    a = ExternalApp(
        tenant_id=current_user.tenant_id,
        name=req.name, description=req.description,
        app_key=key, app_secret_hash=get_password_hash(secret_plain),
        allowed_origins=req.allowed_origins,
        allowed_agent_ids=req.allowed_agent_ids,
        allowed_team_ids=req.allowed_team_ids,
        scopes=req.scopes,
        rate_limit_per_min=req.rate_limit_per_min,
        created_by=current_user.id,
    )
    db.add(a)
    db.commit()
    db.refresh(a)
    get_cors_cache().invalidate()  # new origin may need to take effect immediately
    return SingleResponse(data=ExternalAppCreated(
        **_to_response(a, [], []).model_dump(), app_secret_plain=secret_plain
    ))


@router.get("/{app_id}", response_model=SingleResponse[ExternalAppResponse])
async def get_app(
    app_id: int,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    _require_admin(current_user)
    a = db.get(ExternalApp, app_id)
    if not a or a.tenant_id != current_user.tenant_id:
        raise HTTPException(404, "not found")
    agent_names, team_names = _resolve_names(db, a)
    return SingleResponse(data=_to_response(a, agent_names, team_names))


@router.patch("/{app_id}", response_model=SingleResponse[ExternalAppResponse])
async def update_app(
    app_id: int,
    req: ExternalAppUpdate,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    _require_admin(current_user)
    a = db.get(ExternalApp, app_id)
    if not a or a.tenant_id != current_user.tenant_id:
        raise HTTPException(404, "not found")
    if req.name is not None:
        a.name = req.name
    if req.description is not None:
        a.description = req.description
    if req.allowed_origins is not None:
        a.allowed_origins = req.allowed_origins
    if req.allowed_agent_ids is not None or req.allowed_team_ids is not None:
        # 校验**合并后**的白名单(本次要改的用新值,没改的用旧值)——
        # 已经在库里的越界 id 也要一起拦下,否则脏数据会一直躺着,
        # 而且每次改白名单都把它又写回去。
        _validate_whitelist(
            db,
            current_user.tenant_id,
            req.allowed_agent_ids if req.allowed_agent_ids is not None
            else (a.allowed_agent_ids or []),
            req.allowed_team_ids if req.allowed_team_ids is not None
            else (a.allowed_team_ids or []),
        )
    if req.allowed_agent_ids is not None:
        a.allowed_agent_ids = req.allowed_agent_ids
    if req.allowed_team_ids is not None:
        a.allowed_team_ids = req.allowed_team_ids
    if req.scopes is not None:
        a.scopes = req.scopes
    if req.rate_limit_per_min is not None:
        a.rate_limit_per_min = req.rate_limit_per_min
    if req.is_active is not None:
        a.is_active = req.is_active
    db.commit()
    db.refresh(a)
    get_cors_cache().invalidate()  # origin list may have changed
    agent_names, team_names = _resolve_names(db, a)
    return SingleResponse(data=_to_response(a, agent_names, team_names))


@router.delete("/{app_id}", response_model=SingleResponse[None])
async def delete_app(
    app_id: int,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    _require_admin(current_user)
    a = db.get(ExternalApp, app_id)
    if not a or a.tenant_id != current_user.tenant_id:
        raise HTTPException(404, "not found")
    # Reference protection — same pattern as M13 KB delete (CLAUDE.md §7)
    has_active = db.query(Conversation.id).filter(
        Conversation.external_app_id == a.id,
        Conversation.deleted_at.is_(None),
    ).first()
    if has_active:
        raise HTTPException(409, "app has active conversations, disable instead")
    db.delete(a)
    db.commit()
    get_cors_cache().invalidate()
    return SingleResponse(message="Deleted successfully")


@router.post("/{app_id}/regenerate-secret", response_model=SingleResponse[ExternalAppCreated])
async def regenerate_secret(
    app_id: int,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    _require_admin(current_user)
    a = db.get(ExternalApp, app_id)
    if not a or a.tenant_id != current_user.tenant_id:
        raise HTTPException(404, "not found")
    secret_plain = _gen_app_secret()
    a.app_secret_hash = get_password_hash(secret_plain)
    db.commit()
    db.refresh(a)
    return SingleResponse(data=ExternalAppCreated(
        **_to_response(a, [], []).model_dump(), app_secret_plain=secret_plain
    ))


@router.get("/{app_id}/usage", response_model=SingleResponse[ExternalAppUsage])
async def get_usage(
    app_id: int,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    _require_admin(current_user)
    a = db.get(ExternalApp, app_id)
    if not a or a.tenant_id != current_user.tenant_id:
        raise HTTPException(404, "not found")
    cutoff = datetime.utcnow() - timedelta(days=7)
    active_visitors = db.query(func.count(ExternalVisitor.id)).filter(
        ExternalVisitor.app_id == a.id,
        ExternalVisitor.last_seen_at >= cutoff,
    ).scalar() or 0
    total_conversations = db.query(func.count(Conversation.id)).filter(
        Conversation.external_app_id == a.id,
    ).scalar() or 0
    # token_issues_7d / last_7d_daily: 从 audit_logs 真算(2.1 C.10)。
    # /api/v1/external/auth/token 签发时写入 ``action=TOKEN_ISSUED_ACTION`` 的
    # audit row,这里按 ``resource_id=str(a.id)`` 7d 窗口聚合。命中
    # ``idx_audit_action_time(action, created_at)`` 索引,常数时间。
    token_issues_7d = db.query(func.count(AuditLog.id)).filter(
        AuditLog.action == TOKEN_ISSUED_ACTION,
        AuditLog.resource_id == str(a.id),
        AuditLog.created_at >= cutoff,
    ).scalar() or 0
    # 按 ``func.date(created_at)`` 分桶(MySQL DATE 函数)。返回的是
    # (date_str, count) 元组列表,空桶补 0,旧 → 新 7 个槽对齐到 UTC 自然日。
    today = datetime.utcnow().date()
    day_buckets = {
        (today - timedelta(days=i)).isoformat(): 0 for i in range(7)
    }
    for day_obj, count in db.query(
        func.date(AuditLog.created_at).label("d"),
        func.count(AuditLog.id).label("c"),
    ).filter(
        AuditLog.action == TOKEN_ISSUED_ACTION,
        AuditLog.resource_id == str(a.id),
        AuditLog.created_at >= cutoff,
    ).group_by("d").all():
        # MySQL DATE → Python datetime.date;用 isoformat 跟 dict key 对齐
        day_key = day_obj.isoformat() if hasattr(day_obj, "isoformat") else str(day_obj)
        if day_key in day_buckets:
            day_buckets[day_key] = int(count)
    # 按"最早 → 最新"排,正好 7 个槽
    last_7d_daily = [day_buckets[(today - timedelta(days=i)).isoformat()] for i in range(6, -1, -1)]
    return SingleResponse(data=ExternalAppUsage(
        last_used_at=a.last_used_at.isoformat() if a.last_used_at else None,
        active_visitors_7d=active_visitors,
        total_conversations=total_conversations,
        token_issues_7d=int(token_issues_7d),
        last_7d_daily=last_7d_daily,
    ))
