"""Global ORM tenant-isolation backstop (SQLAlchemy 2.0 loader criteria).

Apply an automatic ``tenant_id`` filter to every ORM query so that a
forgotten ``.filter(Model.tenant_id == ...)`` can no longer leak rows
across tenants.

中文说明
--------

2026-12-22 的多租户隔离审查发现:本项目**零 ORM 级租户过滤** —— 隔离
100% 依赖每个 endpoint 手写 ``.filter()``,漏写一处就是一次越权(审查
确认了 12 处缺口,3 个 P0)。本模块是**兜底层**:即便某个 endpoint 忘了
写租户过滤,ORM 层也会自动补上。

## 机制

用 SQLAlchemy 2.0 的 ``with_loader_criteria`` + ``do_orm_execute`` 事件:

- 事件挂在 ``Session`` 类上,对**所有** session 生效(含 legacy ``db.query()``);
- ``with_loader_criteria`` 生成的是 **loader criteria** —— 它会出现在
  WHERE 里(等价于手写 filter),并且**自动覆盖 relationship 的 lazy load**
  (``kb.docs`` 这种最容易漏的路径);
- 因为它是 loader criteria,ORM 会把它**传播进子查询** —— 用户自己写的
  ``.in_(select(...))`` 里的内层 select 同样会被兜住。

实测覆盖:select / count / func.count / join / lazy load / 嵌套子查询 /
bulk update / bulk delete。

**flush 不会触发本事件** —— ORM 持久化的 INSERT/UPDATE/DELETE 直接走
connection,不经过 ``do_orm_execute``,所以**写侧完全不受影响**(不会
把 UPDATE 的 WHERE 改坏)。

## ⚠️ 为什么用"表达式"而不是"lambda"

``with_loader_criteria(Entity, criteria)`` 的 criteria 既可以是 lambda,
也可以是**普通 SQL 表达式**。本模块选表达式,是因为 lambda 路径有个
**跨租户串味**的坑(实测踩过):

- lambda 缓存键 = ``fn.__code__``(+ 闭包跟踪到的值);
- **同源代码编译出的 code object 是"相等"的**(CPython 的 code 对象按
  内容比较,``a == b`` 且 ``hash(a) == hash(b)``)—— 于是不同租户、
  不同模型的 lambda 会命中**同一条**缓存记录;
- 闭包里放的字面量(比如 ``tenant_id``)会进缓存键,值变了就 miss;
  但**默认参数**不进缓存键 —— 一旦把租户相关的谓词塞进默认参数,
  就会拿上一个租户的编译结果(实测:租户 B 的子表查询带上了租户 A 的
  tenant_id,于是 B 看不见自己的数据、A 反而看得见)。

表达式路径没有这个问题:criterion 直接持有当前的租户值。

## 租户上下文从哪来

本模块读 ``session.info["tenant_id"]``,由鉴权依赖写入:

- ``lumen_api/v1/auth.py::get_current_user`` —— 普通登录用户;
- ``lumen_api/v1/deps.py::get_current_external_app`` —— 外部 widget。

没有租户上下文的场景(celery worker、后台脚本、单元测试直接开 session)
**一律不过滤** —— 保持既有行为,不会把后台任务写死。

## 逃生通道

``session.info["skip_tenant_filter"] = True`` 可以关掉本层的过滤。
两种用途:

1. **平台超管** —— ``is_superuser`` 的用户按文档语义就是"可跨租户操作"
   (``docs/architecture/04-multi-tenant.md`` §5.1),超管的请求默认跳过
   过滤,避免把运维视图(跨租户总览)压成单租户;
2. **确实需要跨租户读的少数场景** —— 用 ``skip_tenant_filter(db)`` 上下文
   管理器,作用域仅限那一段代码。

逃生通道是**显式**的:每个使用点都会出现在 code review 的 diff 里。

## 性能

每条查询固定多挂 N 个 loader option(每个租户作用域模型一个)。实测
(dev DB,热缓存):基线 1.00 ms/查询 → 挂载后 1.48 ms/查询,约 +0.48 ms。
option 对象按 tenant_id 预构造缓存,不现场构造(现场构造会涨到 +1.55 ms)。

## 已知不覆盖的场景

- **没有 ``tenant_id`` 列、也不在任何子表链上的表** —— 平台级表
  (``SystemConfig`` / ``SkillMarketplace`` / ``Tenant``)无从按租户
  过滤,明确排除在兜底层之外(否则构造谓词会直接 AttributeError);
- **``AgentRunRecord`` / ``AgentStepRecord``** —— 内部追踪表,隔离靠
  上游(见 ``_build_registry`` 里的说明);
- **原生 SQL** —— ``db.execute(text("..."))`` 不走 ORM 事件,不覆盖;
- **跨表 JOIN 后按子表列排序/分页的边界情况** —— loader criteria 会
  给 JOIN 进来的表也加谓词,语义上仍然正确,但 SQL 形态会变。
"""

from __future__ import annotations

import importlib
import logging
import pkgutil
import threading
from contextlib import contextmanager
from dataclasses import dataclass
from typing import Any, Iterator, Optional

from sqlalchemy import event, or_, select
from sqlalchemy.orm import Session, with_loader_criteria

from lumen_core.tenant import TenantContext

logger = logging.getLogger(__name__)

# --------------------------------------------------------------------------
# 作用域种类
# --------------------------------------------------------------------------

#: ``tenant_id == 当前租户``(严格等值)
KIND_TENANT = "tenant"
#: ``tenant_id == 当前租户 OR tenant_id IS NULL``(平台内置,所有租户可见)
KIND_GLOBAL_BUILTIN = "global_builtin"
#: 无 ``tenant_id`` 列的子表 —— 靠父表子查询表达可见性
KIND_CHILD = "child"
#: 可见性由别的列决定(目前只有 Skill 的 ``is_builtin``)
KIND_CUSTOM = "custom"
#: 明确不纳入本兜底层(理由见 ``_build_registry``)
KIND_EXCLUDED = "excluded"


@dataclass(frozen=True)
class ScopeSpec:
    """一个模型的租户可见性规则。

    Attributes:
        kind: 作用域种类,见上面 ``KIND_*``。
        fk: ``KIND_CHILD`` 用 —— 子表指向父表的外键列名。
        parent: ``KIND_CHILD`` 用 —— 父模型。
        parent_key: ``KIND_CHILD`` 用 —— 父表的主键列名(多数是 ``id``,
            ``agent_steps.run_id`` 这种指向 ``agent_runs.run_id`` 的除外)。
    """

    kind: str
    fk: Optional[str] = None
    parent: Optional[type] = None
    parent_key: str = "id"


# --------------------------------------------------------------------------
# 策略表
# --------------------------------------------------------------------------


def _model_registry() -> dict[str, type]:
    """返回 ``{表名: 模型类}``。"""
    from lumen_core.database import Base

    # ``local_table`` 的静态类型是 ``FromClause``,没有 ``name`` ——
    # 运行时它是 ``Table``,用 ``getattr`` 取(拿不到就跳过)。
    return {
        getattr(m.local_table, "name", ""): m.class_
        for m in Base.registry.mappers
        if getattr(m.local_table, "name", "")
    }


def _import_all_models() -> None:
    """把 ``lumen_models`` 下的模块全部 import 一遍。

    ORM 模型是**按需注册**的 —— 只有被 import 过的模型才会进
    ``Base.registry``。本模块靠遍历 registry 自动发现"哪些表带
    ``tenant_id``",所以必须先把所有模型都 import 进来,否则新加的
    租户级模型会静默漏掉兜底。
    """
    import lumen_models

    for mod in pkgutil.iter_modules(lumen_models.__path__):
        importlib.import_module(f"lumen_models.{mod.name}")


def _build_registry() -> dict[type, ScopeSpec]:
    """构造 ``{模型类: ScopeSpec}``。

    规则:

    - 表里有 ``tenant_id`` 列 → 默认严格等值(``KIND_TENANT``);
    - ``tenant_id`` 可空且语义是"平台内置,所有租户可见"的 → 额外放行
      ``IS NULL`` 分支(``KIND_GLOBAL_BUILTIN``);
    - 没有 ``tenant_id`` 列的子表 → 挂到父表上(``KIND_CHILD``);
    - 明确排除的 → ``KIND_EXCLUDED``。
    """
    from lumen_models.agent_run import AgentRunRecord, AgentStepRecord
    from lumen_models.eval_dataset import EvalDataset, EvalDatasetItem
    from lumen_models.knowledge import (
        Document,
        DocumentChunk,
        FAQEntry,
        KnowledgeBase,
    )
    from lumen_models.model_config import ModelConfig
    from lumen_models.multimodal_embedding_config import MultimodalEmbeddingConfig
    from lumen_models.skill import Skill
    from lumen_models.stock_asset import StockAsset
    from lumen_models.stock_music import StockMusic
    from lumen_models.workflow_template import WorkflowTemplate
    from lumen_models.workspace import DocumentFolder

    # ``tenant_id`` 可空 + NULL = 平台内置(所有租户可见)
    global_builtin = {
        ModelConfig,
        StockAsset,
        StockMusic,
        WorkflowTemplate,
        EvalDataset,
        MultimodalEmbeddingConfig,
    }

    # 可见性由 ``is_builtin`` 决定 —— Skill 的内置标记是布尔列,不是
    # "tenant_id IS NULL"(见 ``lumen_api/v1/skills.py`` 的既有过滤写法:
    # ``Skill.is_builtin.is_(True) | (Skill.tenant_id == tenant_id)``)。
    custom = {Skill}

    # 明确排除的模型。
    #
    # ``AgentRunRecord``(agent_runs)/ ``AgentStepRecord``(agent_steps)
    # 是内部追踪表 —— 主键是 UUID4 的 ``run_id``,不可枚举;读路径永远
    # 是"已经租户隔离的 conversation / run 拿到 run_id 之后按 run_id 查",
    # 隔离由上游保证。它们的 ``tenant_id`` 可空是**设计如此**
    # ("无租户上下文":外部 widget 触发的回合可能没有租户):把 NULL 当
    # "全局可见"会串租户,当"严格等值"又会静默吞掉 widget 场景的追踪
    # 数据 —— 两头都有害,所以明确排除在兜底层之外,靠上游隔离。
    #
    # ``Tenant``(租户表本身)/ ``SystemConfig`` / ``SkillMarketplace``
    # 是**平台级**表(没有 tenant_id 列,内容对所有租户一致)—— 无从按
    # 租户过滤,靠下面的"没有 tenant_id 列且不是子表 → 排除"分支处理。
    excluded = {AgentRunRecord, AgentStepRecord}

    # 无 ``tenant_id`` 列的子表 → (子模型, 外键列, 父模型, 父表主键列)
    child_links: list[tuple[type, str, type, str]] = [
        (Document, "knowledge_base_id", KnowledgeBase, "id"),
        (DocumentChunk, "document_id", Document, "id"),
        (DocumentFolder, "knowledge_base_id", KnowledgeBase, "id"),
        (FAQEntry, "knowledge_base_id", KnowledgeBase, "id"),
    ]

    # 其余子表在下面按"能明确找到父表"的原则补齐;补不齐的宁可不覆盖,
    # 也不要用一条可能错的谓词把数据静默吞掉。
    try:
        from lumen_models.agent import Agent, AgentKnowledgeBase, AgentTool
        from lumen_models.agent_team import AgentTeam, AgentTeamMember, AgentTeamRoute
        from lumen_models.chat import Conversation, Message
        from lumen_models.eval_run import EvalRun, EvalRunResult
        from lumen_models.external_app import ExternalApp, ExternalVisitor
        from lumen_models.image_asset import ImageAsset
        from lumen_models.notification import Notification
        from lumen_models.skill_dependency import SkillDependency
        from lumen_models.skill_version import SkillVersion
        from lumen_models.user import User
        from lumen_models.workflow import (
            Workflow,
            WorkflowNodeRun,
            WorkflowRun,
            WorkflowVersion,
        )
        from lumen_models.workspace import Workspace
        from lumen_models.workspace_member_permission import WorkspaceMemberPermission

        child_links.extend(
            [
                (Message, "conversation_id", Conversation, "id"),
                (AgentTool, "agent_id", Agent, "id"),
                (AgentKnowledgeBase, "agent_id", Agent, "id"),
                (AgentTeamMember, "team_id", AgentTeam, "id"),
                (AgentTeamRoute, "team_id", AgentTeam, "id"),
                (WorkflowRun, "workflow_id", Workflow, "id"),
                (WorkflowNodeRun, "run_id", WorkflowRun, "id"),
                (WorkflowVersion, "workflow_id", Workflow, "id"),
                (EvalDatasetItem, "dataset_id", EvalDataset, "id"),
                (EvalRun, "dataset_id", EvalDataset, "id"),
                (EvalRunResult, "run_id", EvalRun, "id"),
                (
                    WorkspaceMemberPermission,
                    "workspace_id",
                    Workspace,
                    "id",
                ),
                (ExternalVisitor, "app_id", ExternalApp, "id"),
                (SkillDependency, "skill_id", Skill, "id"),
                (SkillVersion, "skill_id", Skill, "id"),
                (Notification, "user_id", User, "id"),
                (ImageAsset, "document_id", Document, "id"),
            ]
        )
    except ImportError as exc:  # pragma: no cover - 模型重命名时的兜底
        logger.warning("tenant_filter: 部分子表模型 import 失败,已跳过: %s", exc)

    registry: dict[type, ScopeSpec] = {}

    # 1) 有 tenant_id 列的模型
    child_set = {c for c, _fk, _p, _pk in child_links}

    for mapper in _all_mappers():
        model = mapper.class_
        if model in excluded:
            registry[model] = ScopeSpec(kind=KIND_EXCLUDED)
        elif model in child_set:
            # 子表 —— 下面第 2 步补具体的外键
            registry[model] = ScopeSpec(kind=KIND_CHILD)
        elif "tenant_id" not in {c.key for c in mapper.columns}:
            # 没有 tenant_id 列、也不在任何子表链上 —— 无从按租户过滤,
            # 排除(平台级表)。**不能**当成 KIND_TENANT:那种情况下
            # 构造谓词会直接 AttributeError。
            registry[model] = ScopeSpec(kind=KIND_EXCLUDED)
        elif model in custom:
            registry[model] = ScopeSpec(kind=KIND_CUSTOM)
        elif model in global_builtin:
            registry[model] = ScopeSpec(kind=KIND_GLOBAL_BUILTIN)
        else:
            registry[model] = ScopeSpec(kind=KIND_TENANT)

    # 2) 子表
    for child, fk, parent, parent_key in child_links:
        if child in excluded:
            continue
        registry[child] = ScopeSpec(
            kind=KIND_CHILD, fk=fk, parent=parent, parent_key=parent_key
        )

    return registry


def _all_mappers() -> list:
    """返回所有已注册的 mapper(``lumen_models`` 全部 import 后才有内容)。"""
    from lumen_core.database import Base

    return list(Base.registry.mappers)


# --------------------------------------------------------------------------
# 谓词构造
# --------------------------------------------------------------------------


def _visibility_expression(
    model: type, spec: ScopeSpec, tenant_id: int, registry: dict[type, ScopeSpec]
) -> Any:
    """构造某个模型的"可见性"**布尔表达式**(不是 lambda)。

    ⚠️ **为什么用表达式而不是 lambda**:SQLAlchemy 的 loader criteria
    允许传一个普通 SQL 表达式(``with_loader_criteria(Entity, expr)``),
    这样就**完全绕开 lambda 缓存**。而 lambda 路径在这里有个致命的坑:

    - 缓存键 = ``fn.__code__``(+ 闭包跟踪值);
    - **同源代码编译出的 code object 是"相等"的**(CPython 的 code 对象
      按内容比较),所以两个模型 —— 乃至**两个租户** —— 的 lambda 会命中
      同一条缓存记录;
    - 闭包里的字面量(如 ``tenant_id``)会进缓存键,值变了就miss;
      但**默认参数**不进缓存键 —— 一旦把租户相关的谓词塞进默认参数,
      就会跨租户复用旧租户的编译结果(实测:子表查询带上**上一个租户**
      的 tenant_id)。

    表达式路径没有这个问题:criterion 直接持有当前的租户值。
    """
    if spec.kind == KIND_TENANT:
        return model.tenant_id == tenant_id  # type: ignore[attr-defined]
    if spec.kind == KIND_GLOBAL_BUILTIN:
        return or_(
            model.tenant_id == tenant_id,  # type: ignore[attr-defined]
            model.tenant_id.is_(None),  # type: ignore[attr-defined]
        )
    if spec.kind == KIND_CUSTOM:
        return or_(
            model.is_builtin.is_(True),  # type: ignore[attr-defined]
            model.tenant_id == tenant_id,  # type: ignore[attr-defined]
        )
    if spec.kind == KIND_CHILD:
        # 子表没有 tenant_id 列 —— 可见性 = "父表可见":
        #   子表.fk IN (SELECT 父表.pk FROM 父表 WHERE <父表可见性>)
        assert spec.parent is not None and spec.fk is not None
        parent_pred = _visibility_expression(
            spec.parent, registry[spec.parent], tenant_id, registry
        )
        parent_key = getattr(spec.parent, spec.parent_key)
        return getattr(model, spec.fk).in_(  # type: ignore[attr-defined]
            select(parent_key).where(parent_pred)
        )
    raise ValueError(f"tenant_filter: 不支持的 scope kind = {spec.kind!r}")


# --------------------------------------------------------------------------
# 注册表 / option 缓存
# --------------------------------------------------------------------------

_registry: Optional[dict[type, ScopeSpec]] = None
_table_to_model: Optional[dict[str, type]] = None
_option_cache: dict[int, tuple] = {}
_lock = threading.Lock()
_installed = False


def get_registry() -> dict[type, ScopeSpec]:
    """返回(并缓存)``{模型类: ScopeSpec}``。"""
    global _registry, _table_to_model
    with _lock:
        if _registry is None:
            _import_all_models()
            _registry = _build_registry()
            _table_to_model = _model_registry()
            logger.info(
                "tenant_filter: 已注册 %d 个模型的租户作用域", len(_registry)
            )
        return _registry


def _options_for(tenant_id: int) -> tuple:
    """返回该租户的全部 loader option(按 tenant_id 缓存)。"""
    opts = _option_cache.get(tenant_id)
    if opts is None:
        registry = get_registry()
        opts = tuple(
            with_loader_criteria(
                model,
                _visibility_expression(model, spec, tenant_id, registry),
                include_aliases=True,
            )
            for model, spec in registry.items()
            if spec.kind != KIND_EXCLUDED
        )
        _option_cache[tenant_id] = opts
    return opts


def _bulk_where(spec: ScopeSpec, model: type, tenant_id: int, registry: dict[type, ScopeSpec]):
    """bulk update / delete 的 WHERE 补丁。

    loader criteria **不作用于 bulk DML**(SQLAlchemy 的
    ``Query.update()`` / ``Query.delete()`` 走的是 DML 语句,不走 loader),
    所以这里必须单独补一条 WHERE —— 否则
    ``db.query(KnowledgeBase).delete()`` 会删掉**所有租户**的知识库。

    全局内置模型(``tenant_id IS NULL``)在 DML 侧一律用**严格等值**,
    绝不碰 NULL 的全局行。
    """
    if spec.kind in (KIND_TENANT, KIND_GLOBAL_BUILTIN, KIND_CUSTOM):
        return model.tenant_id == tenant_id  # type: ignore[attr-defined]
    if spec.kind == KIND_CHILD:
        return _visibility_expression(model, spec, tenant_id, registry)
    return None


# --------------------------------------------------------------------------
# 事件监听
# --------------------------------------------------------------------------


def _on_orm_execute(state: Any) -> None:
    """``do_orm_execute`` 事件处理 —— 给语句补租户谓词。"""
    session = state.session
    info = getattr(session, "info", None) or {}
    if info.get("skip_tenant_filter"):
        return
    tenant_id = info.get("tenant_id")
    if tenant_id is None:
        return

    registry = get_registry()
    stmt = state.statement

    if state.is_select:
        state.statement = stmt.options(*_options_for(tenant_id))
        return

    if state.is_update or state.is_delete:
        table = getattr(stmt, "table", None)
        # ⚠️ 不能写 ``if table`` —— ClauseElement 没有定义 ``__bool__``,
        # 布尔化会抛 "Boolean value of this clause is not defined"。
        table_to_model = _table_to_model or {}
        model = (
            table_to_model.get(getattr(table, "name", ""))
            if table is not None
            else None
        )
        if model is None:
            return
        spec = registry.get(model)
        if spec is None or spec.kind == KIND_EXCLUDED:
            return
        where = _bulk_where(spec, model, tenant_id, registry)
        if where is not None:
            state.statement = stmt.where(where)


def install_tenant_filter() -> None:
    """安装全局租户过滤(幂等)。

    幂等性很重要:``lumen_main`` 启动时装一次,``get_db`` 里再兜底装
    一次(保证不经过 ``lumen_main`` 的进程 —— 脚本、单测 —— 也能用)。
    """
    global _installed
    with _lock:
        if _installed:
            return
        event.listen(Session, "do_orm_execute", _on_orm_execute)
        _installed = True
    # 立刻建表 —— 模型 import 失败 / 策略写错要在**启动时**炸,而不是
    # 等到第一个请求。
    get_registry()


# --------------------------------------------------------------------------
# 对外 API
# --------------------------------------------------------------------------


def set_tenant_scope(db: Session, tenant_id: int, *, cross_tenant: bool = False) -> None:
    """给 session 打上租户作用域。

    Args:
        db: 当前请求的 session。
        tenant_id: 当前租户 id。
        cross_tenant: 是否允许跨租户读(平台超管)。``True`` 时等价于
            打开 ``skip_tenant_filter``。
    """
    info = db.info
    info["tenant_id"] = tenant_id
    if cross_tenant:
        info["skip_tenant_filter"] = True
    else:
        # 显式清掉 —— 同一个 session 上如果先设过超管作用域,后面再按
        # 普通用户设作用域时不能把"跳过过滤"残留下来。
        info.pop("skip_tenant_filter", None)
    TenantContext.set_tenant_id(tenant_id)


def clear_tenant_scope(db: Session) -> None:
    """清掉 session 上的租户作用域(逃生通道退出时用)。"""
    info = db.info
    info.pop("tenant_id", None)
    info.pop("skip_tenant_filter", None)
    TenantContext.clear()


@contextmanager
def skip_tenant_filter(db: Session) -> Iterator[Session]:
    """逃生通道 —— 在这段代码里关掉 ORM 层的租户过滤。

    典型用法(确实需要跨租户读的少数场景):

    .. code-block:: python

        with skip_tenant_filter(db):
            rows = db.query(Model).all()

    ⚠️ 每个使用点都会出现在 code review 的 diff 里 —— 别把它当"万能
    解法",先想想能不能改成按租户过滤。
    """
    info = db.info
    prev = info.get("skip_tenant_filter")
    info["skip_tenant_filter"] = True
    try:
        yield db
    finally:
        if prev is None:
            info.pop("skip_tenant_filter", None)
        else:
            info["skip_tenant_filter"] = prev
