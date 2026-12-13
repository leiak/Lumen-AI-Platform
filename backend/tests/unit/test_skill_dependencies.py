"""Tests for skill dependencies + topological ordering (P2-4).

覆盖课程(phase 14 lesson 10 —— Voyager)对技能库的两条硬要求:

- **依赖先行** —— Voyager 的 ``Skill.topo_order()`` 用 DFS 后序把技能排成
  "我依赖的排前面"的顺序;
- **依赖环检测** —— 课程 exercise 1:有环就**拒绝**,不能排出一个"看着
  像对"的顺序;
- **版本钉住** —— 课程 exercise 2:"a parent pinned to v1 doesn't magically
  pick up v3" —— 父技能钉住的子技能版本不会**静默**跟着升。

拓扑排序是纯函数,不快不慢地测;依赖边那部分要碰 DB。
"""

from __future__ import annotations

import uuid

import pytest

from lumen_services.skill_dependencies import (
    SkillDependencyCycle,
    build_edge_map,
    declare_dependency,
    list_dependencies,
    list_dependents,
    remove_dependency,
    repin_dependency,
    resolve_order,
    stale_pins,
    topo_sort,
    would_create_cycle,
)


# ---------------------------------------------------------------------------
# 纯函数:拓扑排序
# ---------------------------------------------------------------------------


class TestTopoSort:
    def test_无依赖时保持原序(self):
        assert topo_sort([3, 1, 2], {}) == [3, 1, 2]

    def test_依赖排前面(self):
        # 5 依赖 3,7 依赖 5 → 3 必须最先
        assert topo_sort([7, 5, 3], {5: [3], 7: [5]}) == [3, 5, 7]

    def test_菱形依赖(self):
        # 4 依赖 2 和 3,2/3 都依赖 1
        order = topo_sort([4, 3, 2, 1], {4: [2, 3], 2: [1], 3: [1]})
        assert order.index(1) < order.index(2)
        assert order.index(1) < order.index(3)
        assert order.index(2) < order.index(4)
        assert order.index(3) < order.index(4)

    def test_成环报错(self):
        with pytest.raises(SkillDependencyCycle) as excinfo:
            topo_sort([1, 2], {1: [2], 2: [1]})
        assert excinfo.value.cycle[0] == excinfo.value.cycle[-1]

    def test_自环报错(self):
        with pytest.raises(SkillDependencyCycle):
            topo_sort([1], {1: [1]})

    def test_环路径包含环上节点(self):
        with pytest.raises(SkillDependencyCycle) as excinfo:
            topo_sort([1, 2, 3], {1: [2], 2: [3], 3: [1]})
        assert set(excinfo.value.cycle) == {1, 2, 3}


# ---------------------------------------------------------------------------
# 数据库:依赖边
# ---------------------------------------------------------------------------


@pytest.fixture(scope="module", autouse=True)
def _ensure_tables():
    """建表 —— 幂等。"""
    from lumen_core.database import ensure_skill_dependencies_table

    ensure_skill_dependencies_table()


@pytest.fixture
def db():
    """数据库会话(dev DB)。"""
    from lumen_core.database import SessionLocal

    session = SessionLocal()
    try:
        yield session
    finally:
        session.close()


@pytest.fixture
def skills(db):
    """建三个测试技能,结束清掉。返回按顺序排的 id 列表。"""
    from lumen_models.skill import Skill
    from lumen_models.skill_dependency import SkillDependency
    from lumen_models.skill_version import SkillVersion

    suffix = uuid.uuid4().hex[:8]
    created = []
    for i in range(3):
        row = Skill(
            name=f"dep-test-{suffix}-{i}",
            description=f"dep {i}",
            category="test",
            content=f"content {i}",
            type="prompt",
            is_builtin=False,
            is_active=True,
            version="1.0.0",
        )
        db.add(row)
        created.append(row)
    db.flush()
    ids = [row.id for row in created]
    yield ids
    for skill_id in ids:
        db.query(SkillVersion).filter(SkillVersion.skill_id == skill_id).delete(
            synchronize_session=False
        )
    db.query(SkillDependency).filter(
        SkillDependency.skill_id.in_(ids)
    ).delete(synchronize_session=False)
    db.query(SkillDependency).filter(
        SkillDependency.depends_on_skill_id.in_(ids)
    ).delete(synchronize_session=False)
    db.query(Skill).filter(Skill.id.in_(ids)).delete(synchronize_session=False)
    db.commit()


class TestDeclareDependency:
    def test_声明依赖钉住当前版本(self, db, skills):
        parent, child, _third = skills
        edge = declare_dependency(db, parent, child)
        assert edge.pinned_version == "1.0.0"

    def test_重复声明是改钉子不是加边(self, db, skills):
        parent, child, _third = skills
        declare_dependency(db, parent, child)
        edge = declare_dependency(db, parent, child, pinned_version="1.5.0")
        assert edge.pinned_version == "1.5.0"
        views = list_dependencies(db, parent)
        assert len(views) == 1

    def test_自依赖拒绝(self, db, skills):
        parent, _child, _third = skills
        with pytest.raises(SkillDependencyCycle):
            declare_dependency(db, parent, parent)

    def test_成环拒绝(self, db, skills):
        a, b, c = skills
        declare_dependency(db, a, b)
        declare_dependency(db, b, c)
        # c 依赖 a 会成环 a→b→c→a
        with pytest.raises(SkillDependencyCycle):
            declare_dependency(db, c, a)

    def test_环检测预判(self, db, skills):
        a, b, c = skills
        declare_dependency(db, a, b)
        declare_dependency(db, b, c)
        assert would_create_cycle(db, c, a) is not None
        assert would_create_cycle(db, a, c) is None


class TestDependencyListing:
    def test_列依赖(self, db, skills):
        parent, child, _third = skills
        declare_dependency(db, parent, child)
        views = list_dependencies(db, parent)
        assert len(views) == 1
        assert views[0].depends_on_skill_id == child
        assert views[0].stale is False

    def test_反向列依赖者(self, db, skills):
        parent, child, _third = skills
        declare_dependency(db, parent, child)
        dependents = list_dependents(db, child)
        assert len(dependents) == 1
        assert dependents[0].skill_id == parent

    def test_子技能升版后钉子变陈旧(self, db, skills):
        from lumen_models.skill import Skill

        parent, child, _third = skills
        declare_dependency(db, parent, child)
        dep_skill = db.query(Skill).filter(Skill.id == child).first()
        dep_skill.version = "2.0.0"
        db.flush()

        views = list_dependencies(db, parent)
        assert views[0].stale is True
        assert views[0].current_version == "2.0.0"
        assert len(stale_pins(db, parent)) == 1

    def test_删依赖(self, db, skills):
        parent, child, _third = skills
        declare_dependency(db, parent, child)
        assert remove_dependency(db, parent, child) is True
        assert list_dependencies(db, parent) == []
        # 再删一次是 no-op
        assert remove_dependency(db, parent, child) is False

    def test_显式重钉(self, db, skills):
        from lumen_models.skill import Skill

        parent, child, _third = skills
        declare_dependency(db, parent, child)
        dep_skill = db.query(Skill).filter(Skill.id == child).first()
        dep_skill.version = "2.0.0"
        db.flush()

        pinned = repin_dependency(db, parent, child)
        assert pinned == "2.0.0"
        assert list_dependencies(db, parent)[0].stale is False

    def test_重钉不存在的边返回None(self, db, skills):
        parent, child, _third = skills
        assert repin_dependency(db, parent, child) is None


class TestResolveOrder:
    def test_依赖先行(self, db, skills):
        a, b, c = skills
        # c 依赖 b,b 依赖 a → a,b,c
        declare_dependency(db, b, a)
        declare_dependency(db, c, b)
        order = resolve_order(db, [c, b, a])
        assert order == [a, b, c]

    def test_无依赖时保持原序(self, db, skills):
        assert resolve_order(db, skills) == skills

    def test_成环时退回原序(self, db, skills):
        from lumen_models.skill_dependency import SkillDependency

        a, b, _c = skills
        # 手工塞一条成环的边(正常路径声明不了)
        db.add(SkillDependency(skill_id=a, depends_on_skill_id=b))
        db.add(SkillDependency(skill_id=b, depends_on_skill_id=a))
        db.flush()
        try:
            order = resolve_order(db, [a, b])
            assert order == [a, b]
        finally:
            db.query(SkillDependency).filter(
                SkillDependency.skill_id.in_([a, b])
            ).delete(synchronize_session=False)
            db.commit()

    def test_strict模式成环抛错(self, db, skills):
        from lumen_models.skill_dependency import SkillDependency

        a, b, _c = skills
        db.add(SkillDependency(skill_id=a, depends_on_skill_id=b))
        db.add(SkillDependency(skill_id=b, depends_on_skill_id=a))
        db.flush()
        try:
            with pytest.raises(SkillDependencyCycle):
                resolve_order(db, [a, b], strict=True)
        finally:
            db.query(SkillDependency).filter(
                SkillDependency.skill_id.in_([a, b])
            ).delete(synchronize_session=False)
            db.commit()


class TestEdgeMap:
    def test_边表只含参与者(self, db, skills):
        a, b, c = skills
        declare_dependency(db, c, b)
        edges = build_edge_map(db, [a, b, c])
        assert edges.get(c) == [b]
        assert a not in edges
