"""Shared FastAPI dependencies.

Currently houses ``get_current_external_app`` — the widget equivalent
of ``get_current_user``. Lives here so future cross-cutting deps
(auth rate limiter, request-id injector, etc.) have a home.
"""
from __future__ import annotations

from typing import Optional
from fastapi import Depends, HTTPException
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from pydantic import BaseModel
from sqlalchemy.orm import Session

from lumen_core.database import get_db
from lumen_core.tenant_filter import set_tenant_scope
from lumen_models.agent import Agent
from lumen_models.agent_team import AgentTeam
from lumen_models.external_app import ExternalApp
from lumen_services.external_auth_service import decode_external_token


external_token_scheme = HTTPBearer(auto_error=False)


def filter_whitelist_to_tenant(
    db: Session,
    tenant_id: int,
    agent_ids: list[int],
    team_ids: list[int],
) -> tuple[list[int], list[int]]:
    """把白名单里**不属于本租户**的 agent / team id 剔掉。

    **为什么**(2026-12-22 隔离审查发现):``ExternalApp.allowed_agent_ids``
    是 JSON 列,写入时历史上**没有校验归属**。租户 A 的管理员可以把
    **租户 B 的 agent id** 填进去 —— 于是:

    - 公开 widget 会把 B 的 agent(名字 / 描述 / **KB 绑定**)吐给访客;
    - 访客还能直接跟 B 的 agent 对话 —— 回答落在 B 的知识库上。

    写入侧已经补了校验(``external_apps._validate_whitelist``),这里是
    **读取侧的兜底**:库里可能已经有越界的脏数据(修复之前写入的),
    读的时候必须再挡一次。

    只剔掉越界的,**不报错** —— 读取路径不该因为一条脏数据让整个 widget
    挂掉;越界的 agent 等价于"没配"。
    """
    valid_agents = list(agent_ids)
    if agent_ids:
        found = {
            i for (i,) in db.query(Agent.id).filter(
                Agent.id.in_(agent_ids),
                Agent.tenant_id == tenant_id,
            ).all()
        }
        valid_agents = [i for i in agent_ids if i in found]

    valid_teams = list(team_ids)
    if team_ids:
        found = {
            i for (i,) in db.query(AgentTeam.id).filter(
                AgentTeam.id.in_(team_ids),
                AgentTeam.tenant_id == tenant_id,
            ).all()
        }
        valid_teams = [i for i in team_ids if i in found]

    return valid_agents, valid_teams


class ExternalAppContext(BaseModel):
    """What every /external/* endpoint sees via Depends. Carries the
    decoded JWT claims + the resolved visitor/agent whitelists.

    Not a SQLAlchemy row — endpoints must not accidentally mutate it
    and persist the changes; the model instances are deliberately not
    attached.
    """
    app_id: int
    tenant_id: int
    visitor_id: int
    visitor_uuid: str
    allowed_agent_ids: list[int]
    allowed_team_ids: list[int]
    scopes: list[str]


def get_current_external_app(
    creds: Optional[HTTPAuthorizationCredentials] = Depends(external_token_scheme),
    db: Session = Depends(get_db),
) -> ExternalAppContext:
    if creds is None:
        raise HTTPException(status_code=401, detail="missing bearer token")
    payload = decode_external_token(creds.credentials)
    if not payload or payload.get("iss") != "external-app":
        raise HTTPException(status_code=401, detail="invalid or expired token")
    # Reject tokens missing required claims (defense against token-issuance bugs
    # or future schema drift that would otherwise 500 instead of 401).
    for required in ("app_id", "visitor_id", "visitor_uuid"):
        if payload.get(required) is None:
            raise HTTPException(status_code=401, detail="invalid or expired token")
    # Re-check the app is still active. A JWT signed 5 minutes ago
    # should still be rejected if the admin disabled the app between
    # then and now. This is the kill-switch.
    app = db.get(ExternalApp, payload["app_id"])
    if app is None or not app.is_active:
        raise HTTPException(status_code=401, detail="app revoked")
    # 白名单按租户过滤 —— 库里可能有越界的脏 id(写入侧历史上没校验归属)。
    agent_ids, team_ids = filter_whitelist_to_tenant(
        db, app.tenant_id,
        app.allowed_agent_ids or [], app.allowed_team_ids or [],
    )
    # 打上租户作用域 —— widget 的对话链路也要被 ORM 层的兜底过滤罩住。
    # 外部应用**不是**超管,不能跨租户读。
    set_tenant_scope(db, app.tenant_id)
    return ExternalAppContext(
        app_id=app.id,
        tenant_id=app.tenant_id,
        visitor_id=payload["visitor_id"],
        visitor_uuid=payload["visitor_uuid"],
        allowed_agent_ids=agent_ids,
        allowed_team_ids=team_ids,
        scopes=payload.get("scopes", []),
    )
