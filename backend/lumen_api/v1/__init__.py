from fastapi import APIRouter

from lumen_core.route_order import sort_static_first

from . import auth, knowledge, agent, agent_team, agent_team_runs, workflow, workflow_template, mcp, users, chat, skills, memory, models, notifications, settings, dashboard, document, skill_market, electron_ws, nlp, vision, logs, screen, workflow_nodes, admin_skills, export
from . import image_generation  # M22 /api/v1/image-generation/* (Task 11)
from . import external as external_public  # public /external/* widget routes (Task 7)
from . import external_apps  # admin /external-apps/* routes (placeholder, Task 16 fills in CRUD)
from . import content  # M1 /content-items/* 内容对象

router = APIRouter()


def _include(sub_router: APIRouter) -> None:
    """Mount a sub-router, guaranteeing static paths are matched first.

    Starlette matches routes in **registration order** (first match wins), so
    a sub-router that declares ``GET /{id}`` above ``GET /count`` would have
    its count endpoint shadowed → the request dies with a 422 int_parsing
    error. Sorting each sub-router before mounting it fixes that class of bug
    globally instead of relying on every file keeping its static routes at
    the top.

    See ``lumen_core/route_order.py`` for the rationale.
    """
    sort_static_first(sub_router)
    router.include_router(sub_router)


_include(auth.router)
_include(knowledge.router)
_include(agent.router)
_include(agent_team.router)
_include(agent_team_runs.router)  # /agent-teams/{tid}/runs (M39 P2-5)
_include(workflow.router)
_include(workflow_template.router)
_include(mcp.router)
_include(users.router)
_include(chat.router)
_include(skills.router)
_include(memory.router)
_include(models.router)
_include(notifications.router)
_include(settings.router)
_include(dashboard.router)
_include(document.router)
_include(skill_market.router)
_include(electron_ws.router)
_include(nlp.router)
_include(vision.router)
_include(logs.router)
_include(screen.router)
_include(workflow_nodes.router)
_include(admin_skills.router)  # /api/v1/admin/skills/* (M17)
_include(image_generation.router)  # /api/v1/image-generation/* (M22 / T11)
_include(external_public.router)  # /api/v1/external/* (widget)
_include(external_apps.router)  # /api/v1/external-apps/* (admin placeholder, Task 16)
_include(export.router)  # /api/v1/export/* (chat markdown → PDF/MD export)
_include(content.router)  # /api/v1/content-items/* (M1 内容对象)

# M32: 公众号助手 - 5 个 router (T13 + T22)
#   /api/v1/wx-publisher/accounts/*    (T6, 6 endpoint)
#   /api/v1/wx-publisher/templates/*   (T8, 6 endpoint)
#   /api/v1/wx-publisher/drafts/*      (T10, 9 endpoint + T17, 5 AI/render endpoint)
#   /api/v1/wx-publisher/materials/*   (T12, 4 endpoint)
#   /api/v1/wx-publisher/publish/*     (T22, 2 endpoint)
from .wx_publisher import accounts, templates, drafts, materials, publish
_include(accounts.router)
_include(templates.router)
_include(drafts.router)
_include(materials.router)
_include(publish.router)

# M33: 客户管理(CRM) - 2 个 router
#   /api/v1/customers/*          (CP1 10 endpoint + CP2 跟进 + CP3 AI)
#   /api/v1/customer-fields/*    (CP1 字段定义 4 endpoint)
from . import customer
_include(customer.router)
_include(customer.fields_router)

# M33: 智能问数(Text2SQL) - 2 个 router
#   /api/v1/text2sql/*             (ask / history / schema, 5 endpoint)
#   /api/v1/text2sql/datasources/* (data source CRUD, 4 endpoint)
from . import text2sql, text2sql_datasources
_include(text2sql.router)
_include(text2sql_datasources.router)

# M35: PPT 生成
from . import ppt
_include(ppt.router)  # /api/v1/ppt/*

# M35: 多模态创作基础 - TTS / Subtitle / Playbook
#   /api/v1/tts/*        (TTS jobs + voices + audio streaming)
#   /api/v1/subtitles/*  (SRT generation + download)
#   /api/v1/playbooks/*  (YAML-driven style tokens CRUD)
from . import tts, subtitles, playbooks
_include(tts.router)
_include(subtitles.router)
_include(playbooks.router)

# M36: 视频合成(image + audio + subtitle → mp4)
#   /api/v1/videos/*  (compose / list / detail / download / cancel / delete)
from . import videos
_include(videos.router)

# M36.2.1: 股票素材库(全局 builtin + per-tenant 上传,只读)
#   /api/v1/stock-assets/*  (list / detail / image proxy with Bearer auth)
from . import stock_assets
_include(stock_assets.router)

# M36.2.2: 视频背景音乐库(全局 builtin + per-tenant 上传预留,只读)
#   /api/v1/stock-musics/*  (list / detail / audio file proxy with Bearer auth)
from . import stock_musics
_include(stock_musics.router)

# M37.1: RAG 评测集管理
#   /api/v1/eval/datasets/*  (CRUD + items + bulk-import with partial_errors)
from . import eval_datasets
_include(eval_datasets.router)

# M37.2: RAG 评测 run 管理
#   /api/v1/eval/runs/*  (run lifecycle + 详情 + cancel + compare)
from . import eval_runs
_include(eval_runs.router)

# M38.1: storage backend abstraction
#   /api/v1/storage/health   (probe)
#   /api/v1/storage/local/*  (bearer-auth local proxy)
#   /api/v1/storage/migrate-to-s3  (admin-only cold migration)
from . import storage
_include(storage.router)

# M38.2: workspace + document folder navigation layer
#   /api/v1/workspaces/*            (workspace CRUD + tree)
#   /api/v1/knowledge/{kb_id}/folders  (per-KB folder list + create)
#   /api/v1/folders/{id}/*          (folder single + patch + soft-delete + restore)
#   /api/v1/knowledge/documents/{id}/move  (document move endpoint)
from . import workspace, folders
_include(workspace.router)
_include(folders.router)

# M38.2.x v2: workspace member management (RBAC)
#   /api/v1/workspaces/{id}/members              (GET list / POST invite)
#   /api/v1/workspaces/{id}/members/{user_id}    (PUT update / DELETE remove)
#   /api/v1/workspaces/{id}/transfer-ownership   (POST transfer)
from . import workspace_members  # noqa: E402
_include(workspace_members.router)

# M38.4: Multimodal embedding config CRUD
#   /api/v1/multimodal-configs/*  (list / get / create / update / delete / test)
from . import multimodal_configs  # noqa: E402
_include(multimodal_configs.router)

# Phase 1 Group A 1.5 (2026-09-03): Celery failed tasks DBQ admin endpoints
#   /api/v1/admin/tasks/failed   (list with tenant_id / task_name / acknowledged filters)
#   /api/v1/admin/tasks/{id}/retry (re-dispatch via celery_app.send_task)
#   /api/v1/admin/tasks/{id}/ack  (mark acknowledged)
from . import admin_tasks  # noqa: E402
_include(admin_tasks.router)

# Phase 1 Group B 2.4.7 / B2c (2026-09-04): Alertmanager webhook receiver
#   /api/v1/alerts/webhook  (no-auth AM sink, writes JSON + uvicorn log)
from . import alerts_webhook  # noqa: E402
_include(alerts_webhook.router)
