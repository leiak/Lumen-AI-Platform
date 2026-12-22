from typing import Literal
from fastapi import APIRouter, Depends, HTTPException
from sqlalchemy.orm import Session
from lumen_core.database import get_db
from lumen_schemas.common import SingleResponse
from lumen_schemas.screen import (
    ScreenKpiOverview, ScreenAiCalls, ScreenKnowledge,
    ScreenWorkflows, ScreenTenantsUsers,
)
from lumen_api.v1.auth import require_admin
from lumen_services.aggregate_service import AggregateService
from lumen_services.logging_service import get_logging_service

router = APIRouter(prefix="/screen", tags=["screen"])
_log = get_logging_service()


# ⚠️ 2026-12-22 收紧:这组 endpoint **不再是公开的**。
#
# 之前(2026-06-06)为了「运营大屏免登录渲染」把它们做成了无鉴权,结果
# 匿名请求能拿到**跨租户**的运营聚合:租户总数、活跃租户数、
# top_tenants(按 AI 调用量排名的租户 id + 调用数)、各租户用户增长、
# 全平台 LLM 调用 / 知识库 / 工作流 汇总。``AggregateService`` 是
# **平台级**视角(不带 tenant 过滤),所以任何一个匿名请求都在偷看
# 整个平台的数据。
#
# 现在的策略:一律 ``require_admin``(``is_superuser``)—— 大屏是
# **平台运维**视图,本来就只该给平台管理员看。普通租户管理员也不该
# 看到别的租户。
#
# 配套:``frontend-overview``(11337)加了登录门 —— 登录后拿到的 token
# 存 localStorage,之后所有 /api/v1 请求带上 Authorization 头。


@router.get("/overview", response_model=SingleResponse[ScreenKpiOverview])
def get_overview(
    range: Literal["1h", "24h", "7d", "30d"] = "24h",
    db: Session = Depends(get_db),
    admin_user=Depends(require_admin),
):
    try:
        window = AggregateService.range_to_window(range)
        data = AggregateService(db).overview(window)
        data["range"] = range
        return SingleResponse(data=data)
    except Exception as e:
        _log.error(f"screen/overview failed: {e}")
        raise HTTPException(status_code=500, detail="查询失败")


@router.get("/ai-calls", response_model=SingleResponse[ScreenAiCalls])
def get_ai_calls(
    range: Literal["1h", "24h", "7d", "30d"] = "24h",
    granularity: Literal["minute", "hour", "day"] = "hour",
    db: Session = Depends(get_db),
    admin_user=Depends(require_admin),
):
    try:
        window = AggregateService.range_to_window(range)
        data = AggregateService(db).ai_calls_series(window, granularity)
        return SingleResponse(data=data)
    except Exception as e:
        _log.error(f"screen/ai-calls failed: {e}")
        raise HTTPException(status_code=500, detail="查询失败")


@router.get("/knowledge", response_model=SingleResponse[ScreenKnowledge])
def get_knowledge(
    range: Literal["1h", "24h", "7d", "30d"] = "24h",
    db: Session = Depends(get_db),
    admin_user=Depends(require_admin),
):
    try:
        window = AggregateService.range_to_window(range)
        data = AggregateService(db).knowledge_summary(window)
        return SingleResponse(data=data)
    except Exception as e:
        _log.error(f"screen/knowledge failed: {e}")
        raise HTTPException(status_code=500, detail="查询失败")


@router.get("/workflows", response_model=SingleResponse[ScreenWorkflows])
def get_workflows(
    range: Literal["1h", "24h", "7d", "30d"] = "24h",
    db: Session = Depends(get_db),
    admin_user=Depends(require_admin),
):
    try:
        window = AggregateService.range_to_window(range)
        data = AggregateService(db).workflow_summary(window)
        return SingleResponse(data=data)
    except Exception as e:
        _log.error(f"screen/workflows failed: {e}")
        raise HTTPException(status_code=500, detail="查询失败")


@router.get("/tenants-users", response_model=SingleResponse[ScreenTenantsUsers])
def get_tenants_users(
    range: Literal["1h", "24h", "7d", "30d"] = "24h",
    db: Session = Depends(get_db),
    admin_user=Depends(require_admin),
):
    try:
        window = AggregateService.range_to_window(range)
        data = AggregateService(db).tenant_user_growth(window)
        return SingleResponse(data=data)
    except Exception as e:
        _log.error(f"screen/tenants-users failed: {e}")
        raise HTTPException(status_code=500, detail="查询失败")
