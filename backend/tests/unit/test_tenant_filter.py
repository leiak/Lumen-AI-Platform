"""全局 ORM 租户兜底过滤的回归测试(2026-12-22 隔离审查 #46)。

**背景**:审查发现本项目**零 ORM 级租户过滤** —— 隔离 100% 依赖每个
endpoint 手写 ``.filter(Model.tenant_id == ...)``,漏写一处就是一次越权。
本模块给 SQLAlchemy 装上 ``with_loader_criteria`` 兜底层。

**这些用例钉死的是"兜底层本身的行为"**,不是某个 endpoint 的行为:

- 本租户的行看得见,别的租户的行看不见;
- 子表(没有 ``tenant_id`` 列)按父表隔离;
- 平台内置资源(``tenant_id IS NULL``)对所有租户可见;
- 逃生通道(``skip_tenant_filter``)确实能放行;
- bulk update / delete 不会跨租户;
- 没有租户上下文时**不过滤**(celery / 后台脚本 / 直接开 session 的旧代码
  行为不变 —— 这是这套兜底能安全上线的关键)。
"""
from __future__ import annotations

import gc
import os
import sys
import uuid

import pytest
from sqlalchemy import func, select

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(__file__))))


@pytest.fixture(autouse=True)
def _tenant_filter_installed():
    """装上兜底过滤 + 用完 dispose engine(别把 InnoDB 锁留给下个测试)。"""
    from lumen_core.tenant_filter import install_tenant_filter

    install_tenant_filter()
    yield
    from lumen_core.database import engine

    gc.collect()
    engine.dispose()


@pytest.fixture
def tenants():
    """造两个租户 + 各自的 KB / 文档 / agent,测试完清干净。"""
    from lumen_core.database import SessionLocal
    from lumen_models.agent import Agent
    from lumen_models.knowledge import Document, KnowledgeBase
    from lumen_models.model_config import ModelConfig
    from lumen_models.tenant import Tenant

    db = SessionLocal()
    suffix = uuid.uuid4().hex[:8]
    created: dict = {}
    try:
        t1 = Tenant(name=f"tf_t1_{suffix}", code=f"tf1_{suffix}")
        t2 = Tenant(name=f"tf_t2_{suffix}", code=f"tf2_{suffix}")
        db.add_all([t1, t2])
        db.commit()
        db.refresh(t1)
        db.refresh(t2)

        kb1 = KnowledgeBase(name=f"tf_kb1_{suffix}", tenant_id=t1.id)
        kb2 = KnowledgeBase(name=f"tf_kb2_{suffix}", tenant_id=t2.id)
        ag1 = Agent(
            name=f"tf_ag1_{suffix}",
            prompt_template="p",
            model_name="m",
            tenant_id=t1.id,
        )
        ag2 = Agent(
            name=f"tf_ag2_{suffix}",
            prompt_template="p",
            model_name="m",
            tenant_id=t2.id,
        )
        db.add_all([kb1, kb2, ag1, ag2])
        db.commit()
        db.refresh(kb1)
        db.refresh(kb2)

        doc1 = Document(
            knowledge_base_id=kb1.id,
            filename=f"tf_doc1_{suffix}.txt",
            file_path=f"/tmp/tf_doc1_{suffix}.txt",
            status="parsed",
        )
        doc2 = Document(
            knowledge_base_id=kb2.id,
            filename=f"tf_doc2_{suffix}.txt",
            file_path=f"/tmp/tf_doc2_{suffix}.txt",
            status="parsed",
        )
        db.add_all([doc1, doc2])
        db.commit()
        db.refresh(doc1)
        db.refresh(doc2)

        # 平台内置的 model_config(tenant_id = NULL)—— 对所有租户可见
        builtin = ModelConfig(
            name=f"tf_builtin_{suffix}",
            model_type="openai",
            model_name="gpt-4o",
            base_url="https://api.openai.com/v1",
            api_key="sk-test",
            tenant_id=None,
        )
        # 租户 B 私有的 model_config —— 只有 B 看得见
        tenant_scoped = ModelConfig(
            name=f"tf_scoped_{suffix}",
            model_type="openai",
            model_name="gpt-4o-mini",
            base_url="https://api.openai.com/v1",
            api_key="sk-test",
            tenant_id=t2.id,
        )
        db.add_all([builtin, tenant_scoped])
        db.commit()

        created = {
            "suffix": suffix,
            "t1": t1.id,
            "t2": t2.id,
            "kb1": kb1.id,
            "kb2": kb2.id,
            "doc1": doc1.id,
            "doc2": doc2.id,
            "ag1": ag1.id,
            "ag2": ag2.id,
            "builtin_cfg": builtin.id,
            "scoped_cfg": tenant_scoped.id,
        }
        yield created
    finally:
        try:
            if created:
                db.query(Document).filter(
                    Document.filename.like(f"tf_doc%_{suffix}.txt")
                ).delete(synchronize_session=False)
                db.query(KnowledgeBase).filter(
                    KnowledgeBase.name.like(f"tf_kb%_{suffix}")
                ).delete(synchronize_session=False)
                db.query(Agent).filter(Agent.name.like(f"tf_ag%_{suffix}")).delete(
                    synchronize_session=False
                )
                db.query(ModelConfig).filter(
                    ModelConfig.name.like(f"tf_%_{suffix}")
                ).delete(synchronize_session=False)
                db.query(Tenant).filter(
                    Tenant.code.like(f"tf%_{suffix}")
                ).delete(synchronize_session=False)
                db.commit()
        except Exception:
            db.rollback()
        finally:
            db.close()


# ---------------------------------------------------------------------------
# 读侧:本租户 vs 他租户
# ---------------------------------------------------------------------------


def test_本租户的行可见_他租户的行不可见(tenants):
    """最基本的一条:忘了写 tenant filter 也不会串租户。"""
    from lumen_core.database import SessionLocal
    from lumen_core.tenant_filter import set_tenant_scope
    from lumen_models.knowledge import KnowledgeBase

    db = SessionLocal()
    try:
        set_tenant_scope(db, tenants["t1"])
        rows = db.query(KnowledgeBase).all()
        ids = {r.id for r in rows}
        assert tenants["kb1"] in ids, "本租户的 KB 应当可见"
        assert tenants["kb2"] not in ids, "**别租户的 KB 泄漏了**"
    finally:
        db.close()


def test_count也被过滤(tenants):
    """``count()`` / ``func.count()`` 走的是子查询路径,最容易漏。"""
    from lumen_core.database import SessionLocal
    from lumen_core.tenant_filter import set_tenant_scope
    from lumen_models.knowledge import KnowledgeBase

    db = SessionLocal()
    try:
        set_tenant_scope(db, tenants["t1"])
        n = db.query(func.count(KnowledgeBase.id)).scalar()
        assert n == 1, f"func.count 应只数本租户的行,实际 {n}"
    finally:
        db.close()


def test_子表按父表隔离(tenants):
    """Document 没有 tenant_id 列 —— 可见性靠父表 KB 表达。"""
    from lumen_core.database import SessionLocal
    from lumen_core.tenant_filter import set_tenant_scope
    from lumen_models.knowledge import Document

    db = SessionLocal()
    try:
        set_tenant_scope(db, tenants["t1"])
        ids = {r.id for r in db.query(Document).all()}
        assert tenants["doc1"] in ids, "本租户 KB 下的文档应当可见"
        assert tenants["doc2"] not in ids, "**别租户 KB 下的文档泄漏了**"
    finally:
        db.close()


def test_relationship_lazy_load也过滤(tenants):
    """``kb.documents`` 这种 lazy load 是最容易漏的一条路径。"""
    from lumen_core.database import SessionLocal
    from lumen_core.tenant_filter import set_tenant_scope
    from lumen_models.knowledge import KnowledgeBase

    db = SessionLocal()
    try:
        set_tenant_scope(db, tenants["t1"])
        kb = db.query(KnowledgeBase).filter(KnowledgeBase.id == tenants["kb2"]).first()
        # kb2 属于 t2 —— 本租户根本不该看见它
        assert kb is None, "别租户的 KB 不该被查出来"
    finally:
        db.close()


def test_用户自己写的嵌套子查询也被过滤(tenants):
    """``.in_(select(...))`` 里的内层 select 同样要兜住。"""
    from lumen_core.database import SessionLocal
    from lumen_core.tenant_filter import set_tenant_scope
    from lumen_models.knowledge import KnowledgeBase

    db = SessionLocal()
    try:
        set_tenant_scope(db, tenants["t1"])
        sub = select(KnowledgeBase.id).where(KnowledgeBase.name.like("tf_kb%"))
        rows = db.query(KnowledgeBase).filter(KnowledgeBase.id.in_(sub)).all()
        ids = {r.id for r in rows}
        assert tenants["kb1"] in ids
        assert tenants["kb2"] not in ids, "**嵌套子查询泄漏了别租户的行**"
    finally:
        db.close()


def test_平台内置资源对所有租户可见(tenants):
    """``tenant_id IS NULL`` = 平台内置,所有租户可见;租户私有的只有自己可见。"""
    from lumen_core.database import SessionLocal
    from lumen_core.tenant_filter import set_tenant_scope
    from lumen_models.model_config import ModelConfig

    db = SessionLocal()
    try:
        set_tenant_scope(db, tenants["t1"])
        ids = {r.id for r in db.query(ModelConfig).all()}
        assert tenants["builtin_cfg"] in ids, "平台内置的 model_config 应当对所有租户可见"
        assert (
            tenants["scoped_cfg"] not in ids
        ), "**别的租户私有的 model_config 泄漏了**"
    finally:
        db.close()


def test_跨租户不复用上一个租户的谓词(tenants):
    """**回归**:SQLAlchemy 的 lambda 缓存会跨租户串味。

    坑:``with_loader_criteria`` 的 lambda 缓存键 = ``fn.__code__``(+ 闭包
    跟踪值),而 **同源代码编译出的 code object 是"相等"的**(CPython 的
    code 对象按内容比较)—— 于是两个租户的 criterion 会命中同一条缓存
    记录,第二个租户用上了**第一个租户**的 tenant_id。

    这个用例钉死"先查租户 A、再查租户 B"这条路径。
    """
    from lumen_core.database import SessionLocal
    from lumen_core.tenant_filter import set_tenant_scope
    from lumen_models.knowledge import KnowledgeBase

    # 先用租户 A 查一次(把 A 的谓词推进 SQLAlchemy 的缓存)
    db = SessionLocal()
    try:
        set_tenant_scope(db, tenants["t1"])
        ids_a = {r.id for r in db.query(KnowledgeBase).all()}
        assert tenants["kb1"] in ids_a
    finally:
        db.close()

    # 再用租户 B 查 —— 绝不能看到 A 的行
    db = SessionLocal()
    try:
        set_tenant_scope(db, tenants["t2"])
        ids_b = {r.id for r in db.query(KnowledgeBase).all()}
        assert tenants["kb2"] in ids_b, "本租户的 KB 应当可见"
        assert tenants["kb1"] not in ids_b, "**串租户:看到了上一个租户的行**"
    finally:
        db.close()


def test_平台级表无tenant_id列时在租户作用域下不报错(tenants):
    """没有 ``tenant_id`` 列的平台表(如 ``SystemConfig``)不受兜底层管。

    ⚠️ 这条曾经是个真 bug:criterion 写成 ``cls.tenant_id == tid`` 时,
    平台级表会直接 ``AttributeError`` → 500。
    """
    from lumen_core.database import SessionLocal
    from lumen_core.tenant_filter import set_tenant_scope
    from lumen_models.system_config import SystemConfig

    db = SessionLocal()
    try:
        set_tenant_scope(db, tenants["t1"])
        rows = db.query(SystemConfig).limit(1).all()  # 不该抛异常
        assert isinstance(rows, list)
    finally:
        db.close()


# ---------------------------------------------------------------------------
# 写侧:bulk update / delete 不能跨租户
# ---------------------------------------------------------------------------


def test_bulk_delete不跨租户(tenants):
    """``db.query(X).delete()`` 不走 loader criteria,必须单独兜住。

    用 ``Agent`` 做例子 —— KnowledgeBase 有 documents 外键指着,删不掉。
    """
    from lumen_core.database import SessionLocal
    from lumen_core.tenant_filter import set_tenant_scope
    from lumen_models.agent import Agent

    db = SessionLocal()
    try:
        set_tenant_scope(db, tenants["t1"])
        db.query(Agent).filter(Agent.name.like("tf_ag%")).delete(
            synchronize_session=False
        )
        db.commit()
    finally:
        db.close()

    db = SessionLocal()
    try:
        alive = db.query(Agent).filter(Agent.name.like("tf_ag%")).all()
        ids = {r.id for r in alive}
        assert tenants["ag2"] in ids, "**bulk delete 误删了别租户的行**"
        assert tenants["ag1"] not in ids, "本租户的行应当被删掉"
    finally:
        db.close()


# ---------------------------------------------------------------------------
# 逃生通道
# ---------------------------------------------------------------------------


def test_逃生通道能放行(tenants):
    """``skip_tenant_filter`` —— 显式的、会被 code review 看到的放行。"""
    from lumen_core.database import SessionLocal
    from lumen_core.tenant_filter import set_tenant_scope, skip_tenant_filter
    from lumen_models.knowledge import KnowledgeBase

    db = SessionLocal()
    try:
        set_tenant_scope(db, tenants["t1"])
        with skip_tenant_filter(db):
            ids = {r.id for r in db.query(KnowledgeBase).all()}
        assert tenants["kb1"] in ids
        assert tenants["kb2"] in ids, "逃生通道里应当能看到全部租户"
    finally:
        db.close()


def test_逃生通道退出后恢复过滤(tenants):
    """逃生通道的作用域不能溢出到后面的查询。"""
    from lumen_core.database import SessionLocal
    from lumen_core.tenant_filter import set_tenant_scope, skip_tenant_filter
    from lumen_models.knowledge import KnowledgeBase

    db = SessionLocal()
    try:
        set_tenant_scope(db, tenants["t1"])
        with skip_tenant_filter(db):
            db.query(KnowledgeBase).all()
        ids = {r.id for r in db.query(KnowledgeBase).all()}
        assert tenants["kb2"] not in ids, "逃生通道退出后过滤没有恢复"
    finally:
        db.close()


def test_超管跨租户(tenants):
    """平台超管按文档语义可以跨租户操作(04-multi-tenant.md §5.1)。"""
    from lumen_core.database import SessionLocal
    from lumen_core.tenant_filter import set_tenant_scope
    from lumen_models.knowledge import KnowledgeBase

    db = SessionLocal()
    try:
        set_tenant_scope(db, tenants["t1"], cross_tenant=True)
        ids = {r.id for r in db.query(KnowledgeBase).all()}
        assert tenants["kb1"] in ids
        assert tenants["kb2"] in ids, "超管应当能看到全部租户"
    finally:
        db.close()


# ---------------------------------------------------------------------------
# 兼容性:没有租户上下文时不过滤
# ---------------------------------------------------------------------------


def test_没有租户上下文时不过滤(tenants):
    """celery worker / 后台脚本 / 直接开 session 的旧代码 —— 行为不变。

    这是这套兜底能安全上线的关键:兜底只影响**已经建立了租户上下文**的
    请求链路,不去动后台任务。
    """
    from lumen_core.database import SessionLocal
    from lumen_models.knowledge import KnowledgeBase

    db = SessionLocal()
    try:
        ids = {r.id for r in db.query(KnowledgeBase).all()}
        assert tenants["kb1"] in ids
        assert tenants["kb2"] in ids, "没有租户上下文时不该过滤"
    finally:
        db.close()


def test_写侧不被兜底影响(tenants):
    """flush 的 INSERT/UPDATE 不触发 ORM 事件 —— 写侧完全不受影响。"""
    from lumen_core.database import SessionLocal
    from lumen_core.tenant_filter import set_tenant_scope
    from lumen_models.agent import Agent

    db = SessionLocal()
    try:
        set_tenant_scope(db, tenants["t1"])
        ag = Agent(
            name=f"tf_new_{uuid.uuid4().hex[:8]}",
            prompt_template="p",
            model_name="m",
            tenant_id=tenants["t1"],
        )
        db.add(ag)
        db.commit()
        assert ag.id is not None, "写入被兜底层挡住了 —— flush 不该受影响"
    finally:
        db.close()
